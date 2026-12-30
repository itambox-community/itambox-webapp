#!/usr/bin/env python3
"""Build a deterministic migration inventory without importing Django.

The first-party migration graph is the 1.0 baseline: per app a ``0001_baseline`` (plus the
relation, seed and guard migrations that follow it), each carrying ``replaces`` for the
prerelease identities it supersedes. Those identities are frozen in the checked preflight
manifest; this audit proves the files on disk and the manifest agree.
"""

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

SCHEMA_VERSION = 5
OPERATION_TYPES = (
    "RunPython",
    "RunSQL",
    "SeparateDatabaseAndState",
    "BtreeGistExtension",
    "TrigramExtension",
)
# Operations that install a PostgreSQL extension. They need the CREATE privilege on
# the database, so every migration carrying one needs a reviewed rationale.
EXTENSION_OPERATIONS = ("BtreeGistExtension", "TrigramExtension")

# Reviewed, human-maintained rationale for every migration that does more than the ORM can
# derive from the models. A migration with such operations and no entry here fails the audit,
# so new data or DDL migrations need an explicit review.
REVIEWED_SEMANTICS = {
    "assets.0001_baseline": (
        "Enables the PostgreSQL btree_gist extension required by the asset reservation exclusion constraint."
    ),
    "assets.0004_seed_reference_data": (
        "Seeds the canonical asset status labels and depreciation policies; idempotent and reversible."
    ),
    "assets.0005_core_vocabulary": (
        "Creates the normative core specification vocabulary (choice sets, choices, fields, ordered "
        "fieldsets, category defaults) without creating concrete Asset Types; reconciliation is idempotent "
        "and the reverse is refused."
    ),
    "assets.0006_core_vocabulary_german_translations": (
        "Seeds explicit German translations for the shipped core vocabulary; only the itambox namespace is "
        "matched, tenant-authored definitions are untouched."
    ),
    "assets.0007_asset_type_identity_guard": (
        "Installs the PostgreSQL guard that keeps Asset Type connector identity immutable and refuses hard "
        "deletion of core and library Asset Types; fully reversible."
    ),
    "assets.0008_asset_search_trigram_indexes": (
        "Enables the PostgreSQL pg_trgm extension (trusted since PostgreSQL 13) and adds trigram GIN indexes "
        "on the upper-cased asset name, tag, serial number and notes that global search filters on; the "
        "reverse drops the indexes and keeps the extension."
    ),
    "assets.0009_remove_library_management_kind": (
        "Updates the PostgreSQL Asset Type identity guard function so hard-delete protection applies only to "
        "core Asset Types after retiring the library management kind; fully reversible."
    ),
    "extras.0003_definition_guards": (
        "Installs the PostgreSQL guards for permanent reusable-definition identities, immutable definition "
        "and choice identities and global-field membership rejection; fully reversible."
    ),
    "extras.0005_label_template_object_types": (
        "Binds every existing label template to assets.asset, the only object type the former engine printed, "
        "and moves the never-rendered Data Matrix format to QR; idempotent, schema reverse is the field removal."
    ),
    "extras.0006_event_outbox": (
        "Replaces Event.processed with the pending/processed/dead status: unprocessed events younger than 24 hours "
        "become pending, older ones dead (outbox.backfill_expired); the reverse refuses while events are pending."
    ),
    "extras.0007_backfill_event_tenant": (
        "Repairs the tenant of pending events that 0006 left with a NULL tenant_id: reconstructs the owning tenant from "
        "the referenced object (tenant_id, then tenant_lookup/changelog_tenant_lookup) and marks unassignable events dead "
        "with outbox.backfill_unassigned so they never run global rules; idempotent, reverse is a documented no-op."
    ),
    "extras.0004_drop_legacy_column_default": (
        "Drops a database default that only databases created by earlier prereleases carry, so both histories "
        "converge on one schema; idempotent."
    ),
    "inventory.0003_normalize_component_specs": (
        "Resets legacy non-object Component.specs values (NULL or bare scalar/list) to an empty JSON object so the "
        "structured component detail view has an object root; valid JSON objects are untouched, the pass is "
        "idempotent and the reverse is a documented no-op."
    ),
    "users.0002_unique_constraint_names": (
        "Renames hash-suffixed scim_id unique constraints created by earlier prereleases to the canonical "
        "name a fresh install gets; idempotent."
    ),
}

# Frozen live-import exceptions for migrations that already shipped in a published 1.x
# release. Django serializes model bases, validators and field defaults as live module
# references in auto-generated migrations, and the v1.0.0 vocabulary translation helper
# predates this guard; those files are immutable under the 1.x migration discipline.
# Keys are migration IDs, values are the exact accepted import signatures:
# ``module`` for ``import module`` and ``module:symbol[,symbol]`` for
# ``from module import ...``. New migrations must use ``apps.get_model()`` instead.
MIGRATION_LIVE_IMPORT_ALLOWLIST = {
    "assets.0001_baseline": frozenset({"core.mixins", "core.models"}),
    "assets.0003_cross_app_relations_late": frozenset({"assets.models.lifecycle"}),
    "assets.0006_core_vocabulary_german_translations": frozenset(
        {"assets.services.specifications.core_vocabulary_translations:seed_core_vocabulary_translations"}
    ),
    "assets.0010_assetdiscoverylink": frozenset({"core.models"}),
    "compliance.0001_baseline": frozenset({"compliance.models", "core.mixins", "core.models"}),
    "compliance.0004_signature_provider_configs": frozenset({"core.models"}),
    "core.0001_baseline": frozenset({"core.models"}),
    "core.0006_tenantintegrationconfig_tenantlogindomain_and_more": frozenset({"core.models"}),
    "extras.0001_baseline": frozenset({"core.mixins", "core.models", "core.validators"}),
    "inventory.0001_baseline": frozenset({"core.mixins", "core.models"}),
    "licenses.0001_baseline": frozenset({"core.mixins", "core.models"}),
    "organization.0001_baseline": frozenset({"core.mixins", "core.models", "organization.models"}),
    "procurement.0001_baseline": frozenset({"core.mixins", "core.models"}),
    "software.0001_baseline": frozenset({"core.mixins", "core.models"}),
    "subscriptions.0001_baseline": frozenset({"core.mixins", "core.models"}),
    "users.0001_baseline": frozenset({"core.mixins", "core.models", "core.oidc_identity", "users.models"}),
}


def _call_name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _is_noop(node):
    return (isinstance(node, ast.Name) and node.id == "noop") or (
        isinstance(node, ast.Attribute)
        and node.attr == "noop"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr in {"RunPython", "RunSQL"}
    )


def _literal_string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _migration_class(tree):
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Migration":
            return node
    raise ValueError("missing Migration class")


def _assignment(class_node, name):
    for node in class_node.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
                return node.value
    return None


def _dependencies(node):
    dependencies = []
    special_bootstrap = False
    if not isinstance(node, (ast.List, ast.Tuple)):
        return dependencies, special_bootstrap
    for dependency in node.elts:
        if isinstance(dependency, ast.Tuple) and len(dependency.elts) == 2:
            app = _literal_string(dependency.elts[0])
            name = _literal_string(dependency.elts[1])
            if app and name:
                dependencies.append(f"{app}.{name}")
        elif isinstance(dependency, ast.Call) and _call_name(dependency.func) == "swappable_dependency":
            special_bootstrap = True
    return sorted(dependencies), special_bootstrap


def _replaces(node):
    if node is None:
        return []
    if not isinstance(node, (ast.List, ast.Tuple)):
        raise ValueError("replaces must be a list or tuple of migration targets")
    targets = []
    for target in node.elts:
        if not isinstance(target, ast.Tuple) or len(target.elts) != 2:
            raise ValueError("replaces contains a malformed migration target")
        app = _literal_string(target.elts[0])
        name = _literal_string(target.elts[1])
        if not app or not name:
            raise ValueError("replaces contains a non-literal migration target")
        targets.append(f"{app}.{name}")
    return targets


def _graph_summary(node_ids, edges):
    node_ids = set(node_ids)
    edges = sorted(set(edges))
    targets = {target for _, target in edges}
    sources = {source for source, _ in edges}
    return {
        "edges": [list(edge) for edge in edges],
        "leaves": sorted(node_ids - sources),
        "nodes": sorted(node_ids),
        "roots": sorted(node_ids - targets),
    }


def _has_cycle(node_ids, edges):
    successors = {node_id: [] for node_id in node_ids}
    indegrees = {node_id: 0 for node_id in node_ids}
    for source, target in edges:
        successors[source].append(target)
        indegrees[target] += 1
    ready = sorted(node_id for node_id, degree in indegrees.items() if degree == 0)
    visited = 0
    while ready:
        node_id = ready.pop(0)
        visited += 1
        for target in sorted(successors[node_id]):
            indegrees[target] -= 1
            if indegrees[target] == 0:
                ready.append(target)
                ready.sort()
    return visited != len(indegrees)


def _reverse_argument(call, keyword, position):
    for item in call.keywords:
        if item.arg == keyword:
            return item.value
    if len(call.args) > position:
        return call.args[position]
    return None


def _operation_summary(operations_node):
    summary = {
        operation: {"with_noop_reverse": 0, "with_reverse": 0, "without_reverse": 0}
        for operation in OPERATION_TYPES[:2]
    }
    summary["SeparateDatabaseAndState"] = {"count": 0}
    for extension in EXTENSION_OPERATIONS:
        summary[extension] = {"count": 0}

    if operations_node is None:
        return summary

    for call in (node for node in ast.walk(operations_node) if isinstance(node, ast.Call)):
        operation = _call_name(call.func)
        if operation == "SeparateDatabaseAndState" or operation in EXTENSION_OPERATIONS:
            summary[operation]["count"] += 1
            continue
        if operation not in {"RunPython", "RunSQL"}:
            continue
        reverse = _reverse_argument(
            call,
            "reverse_code" if operation == "RunPython" else "reverse_sql",
            1,
        )
        if reverse is None:
            classification = "without_reverse"
        elif _is_noop(reverse):
            classification = "with_noop_reverse"
        else:
            classification = "with_reverse"
        summary[operation][classification] += 1

    return summary


def _migration_files(source_root):
    return sorted(Path(source_root).glob("*/migrations/[0-9]*.py"))


def _from_import_statement(module, names, lineno):
    return {"kind": "from", "module": module, "names": tuple(sorted(names)), "lineno": lineno}


def _top_level_from_import(node, names):
    if node.module:
        return [(node.module, names)]
    if "*" in names:
        raise ValueError(f"relative star import from the top-level package at line {node.lineno}")
    return [(name, (name,)) for name in names]


def _relative_from_import(node, app):
    """Resolve a relative ImportFrom node to absolute ``(module, names)`` pairs."""

    names = tuple(alias.name for alias in node.names)
    if node.level == 1:
        # ``.`` stays inside the app's migrations package and is a migration-local
        # helper (for example ``from ._core_vocabulary import CORE_VOCABULARY``).
        return []
    if node.level == 2:
        # ``..`` resolves to the app package, so ``from ..models import Asset`` and
        # ``from .. import models`` are live imports of app code.
        return [(f"{app}.{node.module}" if node.module else app, names)]
    if node.level == 3:
        # ``...`` resolves to the top-level package that contains the first-party apps.
        return _top_level_from_import(node, names)
    raise ValueError(f"relative import level {node.level} resolves beyond the top-level package at line {node.lineno}")


def _import_statements(tree, app):
    statements = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                statements.append({"kind": "import", "module": alias.name, "names": (), "lineno": node.lineno})
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved = [(node.module, tuple(alias.name for alias in node.names))] if node.module else []
            else:
                resolved = _relative_from_import(node, app)
            statements.extend(_from_import_statement(module, names, node.lineno) for module, names in resolved)
    return statements


def _live_import_signature(statement):
    if statement["kind"] == "import":
        return statement["module"]
    return f"{statement['module']}:{','.join(statement['names'])}"


def _first_party_app_names(source_root):
    names = {path.parent.parent.name for path in _migration_files(source_root)}
    root = Path(source_root)
    if root.is_dir():
        names.update(child.name for child in root.iterdir() if child.is_dir() and (child / "__init__.py").is_file())
    return names


def _is_first_party_module(module, app_names):
    parts = module.split(".")
    if parts[0] in app_names:
        return True
    return len(parts) > 1 and parts[0] == "itambox" and parts[1] in app_names


def _validate_migration_live_imports(migrations, source_root, allowlist):
    app_names = _first_party_app_names(source_root)
    violations = []
    for migration in migrations:
        allowed = allowlist.get(migration["id"], frozenset())
        for statement in migration["_imports"]:
            if not _is_first_party_module(statement["module"], app_names):
                continue
            signature = _live_import_signature(statement)
            if signature not in allowed:
                violations.append(
                    f"{migration['id']} imports live first-party module {statement['module']} "
                    f"({signature}) at line {statement['lineno']}"
                )
    if violations:
        raise ValueError(
            "migration live-import policy violation (use apps.get_model() inside RunPython): "
            + "; ".join(sorted(violations))
        )


def _read_migration(path, source_root):
    app = path.parent.parent.name
    migration_id = f"{app}.{path.stem}"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        migration_class = _migration_class(tree)
        dependencies, has_swappable_dependency = _dependencies(_assignment(migration_class, "dependencies"))
        run_before, _ = _dependencies(_assignment(migration_class, "run_before"))
        replaces = _replaces(_assignment(migration_class, "replaces"))
        imports = _import_statements(tree, app)
    except (SyntaxError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error
    return {
        "app": app,
        "dependencies": dependencies,
        "id": migration_id,
        "operations": _operation_summary(_assignment(migration_class, "operations")),
        "path": path.relative_to(Path(source_root).parent).as_posix(),
        "replaces": sorted(replaces),
        "run_before": run_before,
        "swappable_user_dependency": has_swappable_dependency,
        "_imports": imports,
    }


def _has_custom_operations(migration):
    operations = migration["operations"]
    return (
        sum(operations["RunPython"].values()) > 0
        or sum(operations["RunSQL"].values()) > 0
        or operations["SeparateDatabaseAndState"]["count"] > 0
        or any(operations[extension]["count"] > 0 for extension in EXTENSION_OPERATIONS)
    )


def _validate_replacements(migrations):
    current_ids = {migration["id"] for migration in migrations}
    seen = {}
    for migration in migrations:
        for target in migration["replaces"]:
            if target.split(".", 1)[0] != migration["app"]:
                raise ValueError(f"{migration['id']} replaces a migration of another app: {target}")
            if target in current_ids:
                raise ValueError(f"{migration['id']} replaces a migration that still exists: {target}")
            if target in seen:
                raise ValueError(f"{target} is replaced by both {seen[target]} and {migration['id']}")
            seen[target] = migration["id"]


def _validate_reviewed_semantics(migrations, reviewed):
    by_id = {migration["id"]: migration for migration in migrations}
    for migration in migrations:
        if _has_custom_operations(migration) and migration["id"] not in reviewed:
            raise ValueError(f"{migration['id']} has custom operations without a reviewed rationale")
    for migration_id in reviewed:
        if migration_id not in by_id or not _has_custom_operations(by_id[migration_id]):
            raise ValueError(f"reviewed rationale names a migration without custom operations: {migration_id}")


def _graph_edges(migrations):
    node_ids = {migration["id"] for migration in migrations}
    apps = {migration["app"] for migration in migrations}
    user_roots = sorted(migration["id"] for migration in migrations if migration["app"] == "users")
    user_root = user_roots[0] if user_roots else None
    edges = set()
    for migration in migrations:
        for dependency in migration["dependencies"]:
            if dependency.split(".", 1)[0] not in apps:
                continue
            if dependency not in node_ids:
                raise ValueError(f"{migration['id']} depends on a missing first-party migration: {dependency}")
            edges.add((dependency, migration["id"]))
        edges.update((migration["id"], target) for target in migration["run_before"] if target in node_ids)
        if migration["swappable_user_dependency"] and user_root and migration["app"] != "users":
            edges.add((user_root, migration["id"]))
    return node_ids, sorted(edges)


def _app_leaves(node_ids, edges):
    same_app_sources = {source for source, target in edges if source.split(".", 1)[0] == target.split(".", 1)[0]}
    app_leaves = {}
    for migration_id in node_ids - same_app_sources:
        app_leaves.setdefault(migration_id.split(".", 1)[0], []).append(migration_id)
    conflicting = {app: sorted(leaves) for app, leaves in app_leaves.items() if len(leaves) != 1}
    if conflicting:
        raise ValueError(f"every app must end in exactly one migration leaf: {sorted(conflicting.items())}")
    return app_leaves


def _build_graph(migrations):
    node_ids, edges = _graph_edges(migrations)
    if _has_cycle(node_ids, edges):
        raise ValueError("first-party migration graph contains a cycle")
    return _graph_summary(node_ids, edges), _app_leaves(node_ids, edges)


def build_inventory(source_root, reviewed_semantics=None, live_import_allowlist=None):
    source_root = Path(source_root)
    reviewed = REVIEWED_SEMANTICS if reviewed_semantics is None else reviewed_semantics
    allowlist = MIGRATION_LIVE_IMPORT_ALLOWLIST if live_import_allowlist is None else live_import_allowlist
    migrations = [_read_migration(path, source_root) for path in _migration_files(source_root)]
    _validate_migration_live_imports(migrations, source_root, allowlist)
    graph, app_leaves = _build_graph(migrations)
    graph["app_leaves"] = sorted(leaves[0] for leaves in app_leaves.values())
    _validate_replacements(migrations)
    _validate_reviewed_semantics(migrations, reviewed)
    replaced = sorted(target for migration in migrations for target in migration["replaces"])
    return {
        "graph": graph,
        "migrations": [
            {
                "dependencies": migration["dependencies"],
                "id": migration["id"],
                "operations": migration["operations"],
                "path": migration["path"],
                "replaces_count": len(migration["replaces"]),
                "reviewed_semantics": reviewed.get(migration["id"]),
                "run_before": migration["run_before"],
            }
            for migration in migrations
        ],
        "replaced_ids": replaced,
        "schema_version": SCHEMA_VERSION,
        "summary": {
            "apps": len({migration["app"] for migration in migrations}),
            "migrations": len(migrations),
            "replacing_migrations": sum(1 for migration in migrations if migration["replaces"]),
            "replaced_identities": len(replaced),
            "reviewed_custom_migrations": len(reviewed),
        },
    }


_PREFLIGHT_MANIFEST_LIST_FIELDS = (
    "first_party_apps",
    "historical_ids",
    "replacement_ids",
    "replacement_target_ids",
    "baseline_ids",
    "replaced_ids",
    "post_transition_ids",
    "post_transition_leaf_ids",
    "current_leaf_ids",
)
_GENERATION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_GENERATION_FIELDS = ("generation", "leaf_ids", "migration_ids")


def load_preflight_manifest(path):
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unable to read migration preflight manifest: {path}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("migration preflight manifest must be a JSON object")
    return manifest


def _manifest_list(manifest, key):
    value = manifest.get(key)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"migration preflight manifest field {key} must be a list of strings")
    if value != sorted(set(value)):
        raise ValueError(f"migration preflight manifest field {key} must be sorted and unique")
    return value


def _assert_manifest_ids(manifest, key, expected):
    actual = manifest.get(key)
    if actual != expected:
        actual_count = len(actual) if isinstance(actual, list) else "invalid"
        raise ValueError(
            f"migration preflight manifest field {key} mismatch: expected {len(expected)}, got {actual_count}"
        )


def _generation_key(value):
    return tuple(int(part) for part in value.split("."))


def _is_generation(value):
    return isinstance(value, str) and _GENERATION_RE.fullmatch(value) is not None


def _validate_release_state_entry(entry, first_party_apps, known_ids):
    if not isinstance(entry, dict) or any(field not in entry for field in _GENERATION_FIELDS):
        raise ValueError(
            "migration preflight manifest release states must be objects with generation, leaf_ids and migration_ids"
        )
    generation = entry.get("generation")
    if not _is_generation(generation):
        raise ValueError("migration preflight manifest release generation must be a semantic version")
    leaf_ids = _manifest_list(entry, "leaf_ids")
    migration_ids = _manifest_list(entry, "migration_ids")
    if len(leaf_ids) != len(first_party_apps) or {item.split(".", 1)[0] for item in leaf_ids} != first_party_apps:
        raise ValueError("migration preflight manifest release leaves must identify every first-party app once")
    if not migration_ids or not set(migration_ids).issubset(known_ids):
        raise ValueError("migration preflight manifest release migrations must be known first-party IDs")
    return generation, leaf_ids, migration_ids


def _validate_release_state_progression(parsed, *, on_disk_ids, current_leaf_ids):
    current_migrations = sorted(on_disk_ids)
    previous_migrations = set()
    for generation, leaf_ids, migration_ids in parsed:
        migrations = set(migration_ids)
        if not migrations.issubset(on_disk_ids):
            raise ValueError(f"migration preflight manifest release {generation} migration is not on disk")
        if not set(leaf_ids).issubset(migrations):
            raise ValueError(f"migration preflight manifest release {generation} leaves are not release migrations")
        if not previous_migrations.issubset(migrations) or previous_migrations == migrations:
            raise ValueError("migration preflight manifest release states must grow strictly and monotonically")
        previous_migrations = migrations
    if parsed[-1][1] != current_leaf_ids:
        raise ValueError("migration preflight manifest current release state must match the current leaves")
    if parsed[-1][2] != current_migrations:
        raise ValueError("migration preflight manifest current release state must match the current migrations")


def _validate_required_checkpoints(manifest, generations):
    checkpoints = manifest.get("required_checkpoints")
    if not isinstance(checkpoints, list) or any(not isinstance(item, str) for item in checkpoints):
        raise ValueError("migration preflight manifest required_checkpoints must be a list of generations")
    if checkpoints != sorted(set(checkpoints), key=_generation_key):
        raise ValueError("migration preflight manifest required_checkpoints must be sorted and unique")
    for checkpoint in checkpoints:
        if checkpoint not in generations:
            raise ValueError("migration preflight manifest required_checkpoints must name a known generation")
        if checkpoint in {generations[0], generations[-1]}:
            raise ValueError("migration preflight manifest required_checkpoints must sit between floor and current")


def _validate_known_release_states(manifest, first_party_apps, known_ids, on_disk_ids):
    floor = manifest.get("upgrade_floor_generation")
    if not _is_generation(floor):
        raise ValueError("migration preflight manifest upgrade_floor_generation must be a semantic version")
    states = manifest.get("known_release_states")
    if not isinstance(states, list) or not states:
        raise ValueError("migration preflight manifest known_release_states must be a non-empty list")
    parsed = [_validate_release_state_entry(entry, first_party_apps, known_ids) for entry in states]
    generations = [item[0] for item in parsed]
    if generations != sorted(set(generations), key=_generation_key):
        raise ValueError("migration preflight manifest release generations must be sorted and unique")
    if generations[0] != floor:
        raise ValueError("migration preflight manifest upgrade floor must be the first known release state")
    _validate_release_state_progression(
        parsed,
        on_disk_ids=on_disk_ids,
        current_leaf_ids=manifest["current_leaf_ids"],
    )
    _validate_required_checkpoints(manifest, generations)


def _git_run(repository_root, args):
    try:
        return subprocess.run(
            ["git", "-C", str(repository_root), *args],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise ValueError("Git is unavailable for migration release snapshot verification") from exc


def _resolve_release_tag(repository_root, generation):
    result = _git_run(repository_root, ["rev-parse", "--verify", "--quiet", f"refs/tags/v{generation}^{{commit}}"])
    if result.returncode:
        return None
    return result.stdout.strip() or None


def _migration_snapshot_entry(path, source):
    app = path.split("/")[1]
    name = path.rsplit("/", 1)[1][:-3]
    try:
        tree = ast.parse(source, filename=path)
        migration_class = _migration_class(tree)
        dependencies, has_swappable_dependency = _dependencies(_assignment(migration_class, "dependencies"))
        run_before, _ = _dependencies(_assignment(migration_class, "run_before"))
        replaces = _replaces(_assignment(migration_class, "replaces"))
    except (SyntaxError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error
    return {
        "app": app,
        "dependencies": dependencies,
        "id": f"{app}.{name}",
        "path": path,
        "replaces": sorted(replaces),
        "run_before": run_before,
        "source": source,
        "swappable_user_dependency": has_swappable_dependency,
    }


def _git_migrations(repository_root, revision):
    listing = _git_run(repository_root, ["ls-tree", "-r", "--name-only", revision, "--", "itambox"])
    if listing.returncode:
        raise ValueError(f"unable to read migration snapshot tree at revision {revision}")
    migrations = []
    for path in sorted(listing.stdout.splitlines()):
        parts = path.split("/")
        if (
            len(parts) != 4
            or parts[0] != "itambox"
            or parts[2] != "migrations"
            or not parts[3].endswith(".py")
            or not parts[3][0].isdigit()
        ):
            continue
        shown = _git_run(repository_root, ["show", f"{revision}:{path}"])
        if shown.returncode:
            raise ValueError(f"unable to read migration snapshot file: {path}")
        migrations.append(_migration_snapshot_entry(path, shown.stdout))
    return migrations


def _snapshot_state(migrations):
    node_ids, edges = _graph_edges(migrations)
    if _has_cycle(node_ids, edges):
        raise ValueError("release snapshot first-party migration graph contains a cycle")
    app_leaves = _app_leaves(node_ids, edges)
    leaves = sorted(leaves[0] for leaves in app_leaves.values())
    migration_ids = sorted(migration["id"] for migration in migrations)
    recorded = {target for migration in migrations for target in migration["replaces"]}
    recorded.update(migration_ids)
    return leaves, migration_ids, recorded


def _validate_published_migrations_unchanged(migrations, repository_root):
    for migration in migrations:
        path = migration["path"]
        current = Path(repository_root) / path
        if not current.is_file():
            raise ValueError(f"released migration was deleted after publication: {path}")
        if current.read_text(encoding="utf-8") != migration["source"]:
            raise ValueError(f"released migration was modified after publication: {path}")


def validate_preflight_manifest_git_objects(manifest, repository_root):
    """Validate release snapshots: tag leaves, recorder rows and migration immutability."""

    states = manifest["known_release_states"]
    for index, state in enumerate(states):
        generation = state["generation"]
        revision = _resolve_release_tag(repository_root, generation)
        if revision is None:
            if index != len(states) - 1:
                raise ValueError(f"migration release snapshot tag is unavailable: v{generation}")
            continue
        migrations = _git_migrations(repository_root, revision)
        leaves, migration_ids, recorded = _snapshot_state(migrations)
        if leaves != state["leaf_ids"]:
            raise ValueError(f"migration release snapshot v{generation} leaves do not match the manifest")
        if migration_ids != state["migration_ids"]:
            raise ValueError(f"migration release snapshot v{generation} migration IDs do not match the manifest")
        expected_recorded = set(manifest["replaced_ids"]) | set(state["migration_ids"])
        if recorded != expected_recorded:
            raise ValueError(
                f"migration release snapshot v{generation} recorded migration IDs do not match the manifest"
            )
        _validate_published_migrations_unchanged(migrations, repository_root)


validate_preflight_manifest_release_snapshots = validate_preflight_manifest_git_objects


def _preflight_manifest_expected_ids(inventory, manifest):
    """Source-derived manifest fields.

    The prerelease identities (historical and replacement ids, plus the legacy post-transition
    rows) are reviewed identity metadata; the source proves them by the union of its ``replaces``.
    """

    current_ids = sorted(migration["id"] for migration in inventory["migrations"])
    replaced = set(inventory["replaced_ids"])
    historical = set(manifest.get("historical_ids", ()))
    replacement = set(manifest.get("replacement_ids", ()))
    legacy_post = replaced - historical - replacement
    leaves = inventory["graph"]["app_leaves"]
    return {
        "first_party_apps": sorted({migration_id.split(".", 1)[0] for migration_id in current_ids}),
        "replaced_ids": sorted(replaced),
        "post_transition_ids": sorted(legacy_post | set(current_ids)),
        "post_transition_leaf_ids": leaves,
        "current_leaf_ids": leaves,
    }


def render_preflight_manifest(inventory, manifest):
    """Refresh source-derived manifest fields without changing reviewed identity metadata."""

    rendered = dict(manifest)
    rendered.update(_preflight_manifest_expected_ids(inventory, manifest))
    return json.dumps(rendered, indent=2, sort_keys=True) + "\n"


def _validate_manifest_sources(inventory, manifest, current_ids):
    legacy = set(manifest["historical_ids"]) | set(manifest["replacement_ids"])
    legacy |= set(manifest["post_transition_ids"]) - current_ids
    if legacy != set(inventory["replaced_ids"]):
        raise ValueError("migration preflight manifest legacy identities do not match the source replaces")
    for key, expected in _preflight_manifest_expected_ids(inventory, manifest).items():
        _assert_manifest_ids(manifest, key, expected)
    if manifest["baseline_ids"] != manifest["replacement_ids"]:
        raise ValueError("migration preflight manifest baseline IDs must equal the replacement IDs")
    if manifest["replacement_target_ids"] != manifest["historical_ids"]:
        raise ValueError("migration preflight manifest replacement targets must equal the historical IDs")


def validate_preflight_manifest(inventory, manifest):
    if manifest.get("schema_version") != 2:
        raise ValueError("migration preflight manifest schema_version must be 2")
    if manifest.get("layout") != "normalized":
        raise ValueError("migration preflight manifest layout must be normalized")
    for key in _PREFLIGHT_MANIFEST_LIST_FIELDS:
        _manifest_list(manifest, key)
    current_ids = {migration["id"] for migration in inventory["migrations"]}
    _validate_manifest_sources(inventory, manifest, current_ids)
    first_party_apps = set(manifest["first_party_apps"])
    known_ids = (
        set(manifest["historical_ids"]) | set(manifest["replacement_ids"]) | set(manifest["post_transition_ids"])
    )
    _validate_known_release_states(manifest, first_party_apps, known_ids, current_ids)
    return manifest


def render_inventory(inventory):
    return json.dumps(inventory, indent=2, sort_keys=True) + "\n"


def _verify_git_snapshot(manifest, repository_root, skip_git_identity_check):
    if skip_git_identity_check:
        print("migration preflight manifest Git identity check explicitly skipped", file=sys.stderr)
        return
    validate_preflight_manifest_git_objects(manifest, repository_root)


def _process_preflight_manifest(inventory, manifest_path, repository_root, *, write, skip_git_identity_check):
    manifest = load_preflight_manifest(manifest_path)
    if write:
        manifest = json.loads(render_preflight_manifest(inventory, manifest))
        validate_preflight_manifest(inventory, manifest)
        _verify_git_snapshot(manifest, repository_root, skip_git_identity_check)
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"wrote migration preflight manifest: {manifest_path}")
        return
    validate_preflight_manifest(inventory, manifest)
    _verify_git_snapshot(manifest, repository_root, skip_git_identity_check)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the audit is stale")
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--manifest", type=Path, help="checked runtime preflight manifest")
    parser.add_argument(
        "--skip-git-identity-check",
        action="store_true",
        help="skip Git-object identity verification for an explicitly isolated fixture run",
    )
    parser.add_argument(
        "--write-preflight-manifest",
        action="store_true",
        help="refresh source-derived fields in the checked runtime preflight manifest",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    repository_root = Path(__file__).resolve().parents[1]
    source_root = args.source_root or repository_root / "itambox"
    canonical_source_root = (repository_root / "itambox").resolve()
    output = args.output or repository_root / "scripts" / "migration_audit.json"
    inventory = build_inventory(source_root)
    manifest_is_requested = source_root.resolve() == canonical_source_root or args.manifest is not None
    if args.write_preflight_manifest and args.check:
        parser.error("--check and --write-preflight-manifest are mutually exclusive")
    if args.write_preflight_manifest and not manifest_is_requested:
        parser.error("--write-preflight-manifest requires the canonical source root or --manifest")
    if manifest_is_requested:
        manifest_path = args.manifest or source_root / "core" / "migration_baseline_manifest.json"
        try:
            _process_preflight_manifest(
                inventory,
                manifest_path,
                repository_root,
                write=args.write_preflight_manifest,
                skip_git_identity_check=args.skip_git_identity_check,
            )
        except ValueError as exc:
            print(f"migration preflight manifest invalid: {exc}", file=sys.stderr)
            return 1
    else:
        print("migration preflight manifest validation skipped for a non-canonical source root", file=sys.stderr)
    rendered = render_inventory(inventory)
    if args.check:
        if not output.exists() or output.read_text(encoding="utf-8") != rendered:
            print(f"migration audit drift: regenerate with {Path(__file__).name}", file=sys.stderr)
            return 1
        print(f"migration audit is current: {output}")
        return 0
    output.write_text(rendered, encoding="utf-8")
    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

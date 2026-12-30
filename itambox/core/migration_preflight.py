"""Read-only recognition of published 1.x migration schema generations."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_PATH = Path(__file__).with_name("migration_baseline_manifest.json")

VALID_MODES = ("upgrade", "postflight")
_GENERATION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_GENERATION_FIELDS = ("generation", "leaf_ids", "migration_ids")

_RESTORE_REMEDIATION = (
    "Stop the candidate, restore the verified predecessor, and compare schema, data, "
    "and protected-canary evidence before retrying."
)
_CURRENT_REMEDIATION = "The database is at the current schema generation; no migration action is required."
_FRESH_REMEDIATION = (
    "Fresh database detected: no django_migrations rows and no ITAMbox application tables exist. "
    "Run the ordinary migration executor to initialize the schema."
)
_RECORDER_MISSING_REMEDIATION = (
    "django_migrations has no first-party rows but ITAMbox application tables already exist. "
    "Stop and restore the verified backup or follow the reviewed recorder-recovery procedure; "
    "do not run migrations against this database."
)
_PRE_1_0_REMEDIATION = (
    "Databases from pre-1.0 prereleases (including v1.0.0-beta.4 and v1.0.0-beta.5) cannot upgrade "
    "directly. Upgrade first to v1.0.0 (or v1.3.1), then rerun migration_baseline_preflight."
)


@dataclass(frozen=True)
class PreflightResult:
    """Safe, machine-readable result of a migration recorder inspection."""

    state: str
    reason_code: str
    exit_code: int
    counts: Mapping[str, int]
    missing_ids: tuple[str, ...] = ()
    unexpected_ids: tuple[str, ...] = ()
    remediation: str = _RESTORE_REMEDIATION
    recognized_origin: str | None = None
    pending_ids: tuple[str, ...] = ()
    required_checkpoint: str | None = None
    required_checkpoint_release: str | None = None
    mode: str = "upgrade"

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "mode": self.mode,
            "state": self.state,
            "reason_code": self.reason_code,
            "exit_code": self.exit_code,
            "counts": dict(self.counts),
            "missing_ids": list(self.missing_ids),
            "unexpected_ids": list(self.unexpected_ids),
            "recognized_origin": self.recognized_origin,
            "pending_ids": list(self.pending_ids),
            "required_checkpoint": self.required_checkpoint,
            "required_checkpoint_release": self.required_checkpoint_release,
            "remediation": self.remediation,
        }


def _manifest_list(manifest: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = manifest.get(key)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"migration preflight manifest field {key} must be a list of strings")
    if value != sorted(set(value)):
        raise ValueError(f"migration preflight manifest field {key} must be sorted and unique")
    return tuple(value)


def _is_generation(value: object) -> bool:
    return isinstance(value, str) and _GENERATION_RE.fullmatch(value) is not None


def _generation_key(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def _validate_manifest_relationships(manifest: Mapping[str, Any], values: Mapping[str, tuple[str, ...]]) -> None:
    if set(values["replacement_target_ids"]) != set(values["historical_ids"]):
        raise ValueError("migration preflight manifest replacement targets do not cover historical IDs")
    if not set(values["post_transition_leaf_ids"]).issubset(values["post_transition_ids"]):
        raise ValueError("migration preflight manifest post-transition leaves are not post-transition IDs")
    if set(values["current_leaf_ids"]) != set(values["post_transition_leaf_ids"]):
        raise ValueError("migration preflight manifest current leaves must equal post-transition leaves")
    if values["baseline_ids"] != values["replacement_ids"]:
        raise ValueError("migration preflight manifest baseline IDs must equal the replacement IDs")
    known_ids = set(values["replacement_ids"]) | set(values["historical_ids"]) | set(values["post_transition_ids"])
    if not set(values["replaced_ids"]).issubset(known_ids):
        raise ValueError("migration preflight manifest replaced IDs are not known migration IDs")
    if not set(values["historical_ids"]).issubset(values["replaced_ids"]):
        raise ValueError("migration preflight manifest replaced IDs must include the historical IDs")
    if not set(values["replacement_ids"]).issubset(values["replaced_ids"]):
        raise ValueError("migration preflight manifest replaced IDs must include the replacement IDs")


def _validate_release_state_entry(
    entry: Any,
    *,
    first_party_apps: set[str],
    known_ids: set[str],
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    if not isinstance(entry, dict) or any(field not in entry for field in _GENERATION_FIELDS):
        raise ValueError("migration preflight manifest known_release_states entries must be objects")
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


def _validate_release_state_progression(
    parsed: list[tuple[str, tuple[str, ...], tuple[str, ...]]],
    *,
    current_on_disk_ids: tuple[str, ...],
    current_leaf_ids: tuple[str, ...],
) -> None:
    current_on_disk = set(current_on_disk_ids)
    previous_migrations: set[str] = set()
    for _generation, leaf_ids, migration_ids in parsed:
        migrations = set(migration_ids)
        if not migrations.issubset(current_on_disk):
            raise ValueError("migration preflight manifest release migrations are not on-disk migrations")
        if not set(leaf_ids).issubset(migrations):
            raise ValueError("migration preflight manifest release leaves must be release migrations")
        if not previous_migrations.issubset(migrations) or previous_migrations == migrations:
            raise ValueError("migration preflight manifest release states must grow strictly and monotonically")
        previous_migrations = migrations
    if parsed[-1][1] != current_leaf_ids:
        raise ValueError("migration preflight manifest current release state must match the current leaves")
    if parsed[-1][2] != current_on_disk_ids:
        raise ValueError("migration preflight manifest current release state must match the current migrations")


def _validate_required_checkpoints(manifest: Mapping[str, Any], generations: list[str]) -> None:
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


def _validate_release_states(manifest: Mapping[str, Any], values: Mapping[str, tuple[str, ...]]) -> None:
    first_party_apps = set(values["first_party_apps"])
    known_ids = set(values["replacement_ids"]) | set(values["historical_ids"]) | set(values["post_transition_ids"])
    floor = manifest.get("upgrade_floor_generation")
    if not _is_generation(floor):
        raise ValueError("migration preflight manifest upgrade_floor_generation must be a semantic version")
    states = manifest.get("known_release_states")
    if not isinstance(states, list) or not states:
        raise ValueError("migration preflight manifest known_release_states must be a non-empty list")
    parsed = [
        _validate_release_state_entry(entry, first_party_apps=first_party_apps, known_ids=known_ids) for entry in states
    ]
    generations = [item[0] for item in parsed]
    if generations != sorted(set(generations), key=_generation_key):
        raise ValueError("migration preflight manifest release generations must be sorted and unique")
    if generations[0] != floor:
        raise ValueError("migration preflight manifest upgrade floor must be the first known release state")
    legacy = set(values["replaced_ids"]) - set(values["historical_ids"]) - set(values["replacement_ids"])
    current_on_disk = sorted(set(values["post_transition_ids"]) - legacy)
    _validate_release_state_progression(
        parsed,
        current_on_disk_ids=tuple(current_on_disk),
        current_leaf_ids=values["current_leaf_ids"],
    )
    _validate_required_checkpoints(manifest, generations)


def _validate_manifest_shape(manifest: Mapping[str, Any]) -> None:
    if manifest.get("schema_version") != 2:
        raise ValueError("migration preflight manifest schema_version must be 2")
    if manifest.get("layout") != "normalized":
        raise ValueError("migration preflight manifest layout must be normalized")
    fields = (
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
    values = {key: _manifest_list(manifest, key) for key in fields}
    _validate_manifest_relationships(manifest, values)
    _validate_release_states(manifest, values)


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    """Load and validate the checked manifest without importing migrations."""

    manifest_path = MANIFEST_PATH if path is None else Path(path)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("unable to read migration preflight manifest") from exc
    if not isinstance(manifest, dict):
        raise ValueError("migration preflight manifest must be a JSON object")
    _validate_manifest_shape(manifest)
    return manifest


def _manifest_sets(manifest: Mapping[str, Any]) -> dict[str, Any]:
    historical = frozenset(manifest["historical_ids"])
    replacement = frozenset(manifest["replacement_ids"])
    baseline = frozenset(manifest["baseline_ids"])
    post_transition = frozenset(manifest["post_transition_ids"])
    replaced = frozenset(manifest["replaced_ids"])
    states = tuple(
        (
            state["generation"],
            frozenset(state["leaf_ids"]),
            replaced | frozenset(state["migration_ids"]),
        )
        for state in manifest["known_release_states"]
    )
    return {
        "first_party_apps": frozenset(manifest["first_party_apps"]),
        "historical": historical,
        "replacement": replacement,
        "baseline": baseline,
        "post_transition": post_transition,
        "post_transition_leaf": frozenset(manifest["post_transition_leaf_ids"]),
        "replaced": replaced,
        "known": historical | replacement | post_transition,
        "states": states,
        "state_index": {generation: index for index, (generation, _, _) in enumerate(states)},
        "checkpoints": tuple(manifest["required_checkpoints"]),
        "current_recorded": states[-1][2],
    }


def _observed(sets: Mapping[str, Any], applied_fp: set[str]) -> dict[str, set[str]]:
    return {
        "historical": applied_fp & sets["historical"],
        "replacement": applied_fp & sets["replacement"],
        "baseline": applied_fp & sets["baseline"],
        "post_transition": applied_fp & sets["post_transition"],
        "post_transition_leaf": applied_fp & sets["post_transition_leaf"],
    }


def _counts(sets: Mapping[str, Any], applied_fp: set[str], observed: Mapping[str, set[str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in ("historical", "replacement", "baseline", "post_transition", "post_transition_leaf"):
        expected = sets[name]
        counts[f"{name}_expected"] = len(expected)
        counts[f"{name}_observed"] = len(observed[name] & expected)
    counts["replaced_expected"] = len(sets["replaced"])
    counts["replaced_observed"] = len(applied_fp & sets["replaced"])
    counts["first_party_observed"] = len(applied_fp)
    return counts


def _exit_code(state: str, mode: str) -> int:
    if state == "current":
        return 0
    if state in {"upgrade-ready", "fresh-database"}:
        return 0 if mode == "upgrade" else 1
    return 1


def _result(
    *,
    sets: Mapping[str, Any],
    applied_fp: set[str],
    observed: Mapping[str, set[str]],
    mode: str,
    state: str,
    reason_code: str,
    missing_ids: Iterable[str] = (),
    unexpected_ids: Iterable[str] = (),
    remediation: str = _RESTORE_REMEDIATION,
    recognized_origin: str | None = None,
    pending_ids: Iterable[str] = (),
    required_checkpoint: str | None = None,
) -> PreflightResult:
    return PreflightResult(
        state=state,
        reason_code=reason_code,
        exit_code=_exit_code(state, mode),
        counts=_counts(sets, applied_fp, observed),
        missing_ids=tuple(sorted(set(missing_ids))),
        unexpected_ids=tuple(sorted(set(unexpected_ids))),
        remediation=remediation,
        recognized_origin=recognized_origin,
        pending_ids=tuple(sorted(set(pending_ids))),
        required_checkpoint=required_checkpoint,
        required_checkpoint_release=f"v{required_checkpoint}" if required_checkpoint else None,
        mode=mode,
    )


def _classify_empty_database(
    *,
    sets: Mapping[str, Any],
    observed: Mapping[str, set[str]],
    mode: str,
    application_tables_present: bool,
) -> PreflightResult:
    if application_tables_present:
        return _result(
            sets=sets,
            applied_fp=set(),
            observed=observed,
            mode=mode,
            state="recorder-missing-on-populated-db",
            reason_code="RECORDER_MISSING_ON_POPULATED_DB",
            remediation=_RECORDER_MISSING_REMEDIATION,
        )
    return _result(
        sets=sets,
        applied_fp=set(),
        observed=observed,
        mode=mode,
        state="fresh-database",
        reason_code="FRESH_DATABASE",
        remediation=_FRESH_REMEDIATION,
    )


def _classify_known_generation(
    *,
    sets: Mapping[str, Any],
    applied_fp: set[str],
    observed: Mapping[str, set[str]],
    mode: str,
    index: int,
    generation: str,
) -> PreflightResult:
    if index == len(sets["states"]) - 1:
        return _result(
            sets=sets,
            applied_fp=applied_fp,
            observed=observed,
            mode=mode,
            state="current",
            reason_code="CURRENT",
            remediation=_CURRENT_REMEDIATION,
        )
    checkpoint = next(
        (name for name in sets["checkpoints"] if sets["state_index"][name] > index),
        None,
    )
    if checkpoint is not None:
        remediation = (
            f"Release v{checkpoint} is a required upgrade checkpoint. Upgrade first to v{checkpoint}, "
            "then rerun migration_baseline_preflight before upgrading further."
        )
        return _result(
            sets=sets,
            applied_fp=applied_fp,
            observed=observed,
            mode=mode,
            state="checkpoint-required",
            reason_code="CHECKPOINT_REQUIRED",
            remediation=remediation,
            recognized_origin=generation,
            required_checkpoint=checkpoint,
        )
    pending = sorted(sets["current_recorded"] - applied_fp)
    remediation = (
        f"Recognized published schema generation {generation} with {len(pending)} pending migration(s). "
        "Run the ordinary migration executor to apply them."
    )
    return _result(
        sets=sets,
        applied_fp=applied_fp,
        observed=observed,
        mode=mode,
        state="upgrade-ready",
        reason_code="UPGRADE_READY",
        remediation=remediation,
        recognized_origin=generation,
        pending_ids=pending,
    )


def _classify_complete_baseline(
    *,
    sets: Mapping[str, Any],
    applied_fp: set[str],
    observed: Mapping[str, set[str]],
    mode: str,
) -> PreflightResult:
    for index, (generation, _leaf_ids, recorded_ids) in enumerate(sets["states"]):
        if applied_fp == recorded_ids:
            return _classify_known_generation(
                sets=sets,
                applied_fp=applied_fp,
                observed=observed,
                mode=mode,
                index=index,
                generation=generation,
            )
    return _result(
        sets=sets,
        applied_fp=applied_fp,
        observed=observed,
        mode=mode,
        state="interrupted-or-unreleased-state",
        reason_code="INTERRUPTED_OR_UNRELEASED_STATE",
        missing_ids=sets["current_recorded"] - applied_fp,
        unexpected_ids=applied_fp - sets["current_recorded"],
        remediation=(
            "The applied first-party migration set matches no published schema generation. "
            "Stop; do not continue migrating. Restore the verified predecessor backup and compare "
            "schema, data, and protected-canary evidence before retrying."
        ),
    )


def classify_applied_migrations(
    applied_ids: Iterable[str],
    manifest: Mapping[str, Any],
    mode: str = "upgrade",
    *,
    application_tables_present: bool = False,
) -> PreflightResult:
    """Classify first-party recorder IDs without changing database state."""

    if mode not in VALID_MODES:
        raise ValueError(f"unsupported migration preflight mode: {mode}")
    _validate_manifest_shape(manifest)
    sets = _manifest_sets(manifest)
    applied = {item for item in applied_ids if isinstance(item, str)}
    applied_fp = {item for item in applied if item.split(".", 1)[0] in sets["first_party_apps"]}
    observed = _observed(sets, applied_fp)
    unknown = applied_fp - sets["known"]
    if unknown:
        return _result(
            sets=sets,
            applied_fp=applied_fp,
            observed=observed,
            mode=mode,
            state="mixed-or-unknown-first-party-state",
            reason_code="UNKNOWN_FIRST_PARTY_MIGRATION",
            unexpected_ids=unknown,
        )
    if not applied_fp:
        return _classify_empty_database(
            sets=sets,
            observed=observed,
            mode=mode,
            application_tables_present=application_tables_present,
        )
    if applied_fp.issubset(sets["replaced"]):
        return _result(
            sets=sets,
            applied_fp=applied_fp,
            observed=observed,
            mode=mode,
            state="unsupported-pre-1-0-state",
            reason_code="UNSUPPORTED_PRE_1_0_STATE",
            remediation=_PRE_1_0_REMEDIATION,
        )
    if not sets["replaced"].issubset(applied_fp):
        return _result(
            sets=sets,
            applied_fp=applied_fp,
            observed=observed,
            mode=mode,
            state="partial-normalized-baseline",
            reason_code="NORMALIZED_BASELINE_INCOMPLETE",
            missing_ids=sets["replaced"] - applied_fp,
        )
    return _classify_complete_baseline(sets=sets, applied_fp=applied_fp, observed=observed, mode=mode)


def application_tables_present(table_names: Iterable[str], manifest: Mapping[str, Any]) -> bool:
    """Return whether any first-party ITAMbox application table exists."""

    prefixes = tuple(f"{app}_" for app in manifest["first_party_apps"])
    return any(isinstance(name, str) and name.startswith(prefixes) for name in table_names)


def manifest_invalid_result(mode: str = "upgrade") -> PreflightResult:
    """Return a safe, structured failure for an unusable checked manifest."""

    return PreflightResult(
        state="migration-preflight-manifest-invalid",
        reason_code="MIGRATION_PREFLIGHT_MANIFEST_INVALID",
        exit_code=1,
        counts={},
        remediation="Restore the checked manifest from the exact reviewed source before retrying; do not run cleanup.",
        mode=mode,
    )


def recorder_unavailable_result(mode: str = "upgrade") -> PreflightResult:
    """Return a safe failure for an unreadable migration recorder."""

    return PreflightResult(
        state="migration-recorder-unavailable",
        reason_code="MIGRATION_RECORDER_UNAVAILABLE",
        exit_code=1,
        counts={},
        remediation=_RESTORE_REMEDIATION,
        mode=mode,
    )


def format_table(result: PreflightResult) -> str:
    """Render a human-readable result without database or secret values."""

    lines = [f"state: {result.state}", f"reason_code: {result.reason_code}", f"exit_code: {result.exit_code}"]
    for name, value in result.counts.items():
        lines.append(f"{name}: {value}")
    if result.missing_ids:
        lines.append(f"missing_ids: {', '.join(result.missing_ids)}")
    if result.unexpected_ids:
        lines.append(f"unexpected_ids: {', '.join(result.unexpected_ids)}")
    if result.recognized_origin:
        lines.append(f"recognized_origin: {result.recognized_origin}")
    if result.pending_ids:
        lines.append(f"pending_ids: {', '.join(result.pending_ids)}")
    if result.required_checkpoint:
        lines.append(f"required_checkpoint: {result.required_checkpoint}")
    if result.required_checkpoint_release:
        lines.append(f"required_checkpoint_release: {result.required_checkpoint_release}")
    lines.append(f"remediation: {result.remediation}")
    return "\n".join(lines)

#!/usr/bin/env python3
"""Create fail-closed negative database states by editing the migration recorder.

The negative cases exercise the classifier's refusal paths without running
destructive migrations. Each subcommand makes a copy of the restored fixture
database fail in exactly one documented way.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import psycopg


def _conninfo(args: argparse.Namespace) -> str:
    params: dict[str, str] = {"dbname": args.dbname}
    for key, value in (
        ("host", args.host),
        ("port", args.port),
        ("user", args.user),
        ("password", args.password),
    ):
        if value:
            params[key] = str(value)
    if args.sslmode:
        params["sslmode"] = args.sslmode
    return " ".join(f"{key}={value}" for key, value in params.items())


def _text(value: object) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _applied(connection: psycopg.Connection, first_party_apps: set[str]) -> set[str]:
    rows = connection.execute("SELECT app, name FROM django_migrations").fetchall()
    return {f"{_text(app)}.{_text(name)}" for app, name in rows if _text(app) in first_party_apps}


def _replace_first_party_rows(connection: psycopg.Connection, first_party_apps: set[str], ids: list[str]) -> None:
    with connection.transaction():
        connection.execute(
            "DELETE FROM django_migrations WHERE app = ANY(%s)",
            [sorted(first_party_apps)],
        )
        for migration_id in sorted(ids):
            app_label, name = migration_id.split(".", 1)
            connection.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES (%s, %s, now())",
                (app_label, name),
            )


def mutate_pre_1_0(connection: psycopg.Connection, manifest: dict, variant: str) -> dict:
    first_party_apps = set(manifest["first_party_apps"])
    if variant == "beta4":
        ids = sorted(manifest["historical_ids"])
    elif variant == "beta5":
        ids = sorted(set(manifest["historical_ids"]) | set(manifest["replacement_ids"]))
    else:
        raise ValueError(f"unknown pre-1.0 variant: {variant}")
    _replace_first_party_rows(connection, first_party_apps, ids)
    return {"variant": variant, "rows": len(ids)}


def mutate_interrupted(connection: psycopg.Connection, manifest: dict) -> dict:
    first_party_apps = set(manifest["first_party_apps"])
    applied = _applied(connection, first_party_apps)
    states = [set(manifest["replaced_ids"]) | set(state["migration_ids"]) for state in manifest["known_release_states"]]
    pending = sorted(states[-1] - applied)
    chosen = None
    for migration_id in pending:
        if applied | {migration_id} not in states:
            chosen = migration_id
            break
    if chosen is None:
        raise RuntimeError("could not construct an interrupted partial migration state")
    app_label, name = chosen.split(".", 1)
    with connection.transaction():
        connection.execute(
            "INSERT INTO django_migrations (app, name, applied) VALUES (%s, %s, now())",
            (app_label, name),
        )
    return {"inserted": chosen, "applied_first_party": len(applied) + 1}


def mutate_recorder_missing(connection: psycopg.Connection, manifest: dict) -> dict:
    first_party_apps = sorted(manifest["first_party_apps"])
    with connection.transaction():
        connection.execute("DELETE FROM django_migrations WHERE app = ANY(%s)", [first_party_apps])
    return {"deleted_first_party_rows": True}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("pre-1-0-beta4", "pre-1-0-beta5", "interrupted", "recorder-missing"))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--dbname", default=os.environ.get("ITAMBOX_DB_NAME", ""))
    parser.add_argument("--host", default=os.environ.get("ITAMBOX_DB_HOST", ""))
    parser.add_argument("--port", default=os.environ.get("ITAMBOX_DB_PORT", ""))
    parser.add_argument("--user", default=os.environ.get("ITAMBOX_DB_USER", ""))
    parser.add_argument("--password", default=os.environ.get("ITAMBOX_DB_PASSWORD", ""))
    parser.add_argument("--sslmode", default=os.environ.get("ITAMBOX_DB_SSLMODE", ""))
    args = parser.parse_args(argv)
    if not args.dbname:
        parser.error("--dbname or ITAMBOX_DB_NAME is required")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    with psycopg.connect(_conninfo(args), autocommit=False) as connection:
        if args.case == "pre-1-0-beta4":
            result = mutate_pre_1_0(connection, manifest, "beta4")
        elif args.case == "pre-1-0-beta5":
            result = mutate_pre_1_0(connection, manifest, "beta5")
        elif args.case == "interrupted":
            result = mutate_interrupted(connection, manifest)
        else:
            result = mutate_recorder_missing(connection, manifest)
    print(json.dumps({"case": args.case, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

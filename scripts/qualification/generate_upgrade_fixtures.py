#!/usr/bin/env python3
"""Generate the deterministic, sanitized 1.x upgrade SQL fixtures.

For every required anchor release the generator:

1. checks out the exact published Git tag in a clean worktree;
2. migrates a fresh PostgreSQL database with that release's own migrations;
3. injects the fixed synthetic canary dataset (no production data or secrets);
4. emits a normalized plain-SQL dump (gzip -9, stable metadata) and pins its
   SHA-256 and byte size in ``scripts/qualification/fixtures/manifest.json``.

The declared schema generation is derived from the database's migration
recorder and matched against the checked ``migration_baseline_manifest.json``.
The generator requires a reachable PostgreSQL server and a PostgreSQL 18
``pg_dump`` client (override with ``ITAMBOX_QUALIFICATION_PG_DUMP``); it never
touches a running deployment.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent / "upgrade_qualification"))

from fixture_manifest import MANIFEST_NAME, SCHEMA_VERSION, sha256_file  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPO_ROOT / "scripts" / "qualification" / "fixtures"
HELPERS_DIR = REPO_ROOT / "scripts" / "qualification" / "upgrade_qualification"
BASELINE_MANIFEST = REPO_ROOT / "itambox" / "core" / "migration_baseline_manifest.json"
PACKAGE_IMAGE = "ghcr.io/itambox-community/itambox-webapp"
ANCHORS = ("v1.0.0", "v1.0.2", "v1.2.0", "v1.3.1")
_DROP_LINE_PREFIXES = (
    b"\\restrict ",
    b"\\unrestrict ",
    b"-- Dumped from database version ",
    b"-- Dumped by pg_dump version ",
    b"SET transaction_timeout = 0;",
)
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _database_env(dbname: str) -> dict[str, str]:
    env = os.environ.copy()
    host = env.get("ITAMBOX_DB_HOST", "")
    port = env.get("ITAMBOX_DB_PORT", "")
    user = env.get("ITAMBOX_DB_USER", "")
    password = env.get("ITAMBOX_DB_PASSWORD", "")
    sslmode = env.get("ITAMBOX_DB_SSLMODE", "")
    env.update(
        {
            "ITAMBOX_ENV": "dev",
            "ITAMBOX_DB_NAME": dbname,
            "ITAMBOX_DB_HOST": host,
            "ITAMBOX_DB_PORT": port,
            "ITAMBOX_DB_USER": user,
            "ITAMBOX_DB_PASSWORD": password,
            "ITAMBOX_DB_SSLMODE": sslmode,
            "PGHOST": host,
            "PGPORT": port,
            "PGUSER": user,
            "PGSSLMODE": sslmode,
        }
    )
    if password:
        env["PGPASSWORD"] = password
    else:
        env.pop("PGPASSWORD", None)
    return env


def _run(
    command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace")
        stdout = result.stdout.decode("utf-8", "replace")
        raise RuntimeError(
            f"command failed (rc={result.returncode}): {' '.join(command)}\n"
            f"--- stdout ---\n{stdout[-2000:]}\n--- stderr ---\n{stderr[-3000:]}"
        )
    return result


def _text(value: object) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _admin_connect():
    params = {
        "dbname": "postgres",
        "host": os.environ.get("ITAMBOX_DB_HOST", ""),
        "port": os.environ.get("ITAMBOX_DB_PORT", ""),
        "user": os.environ.get("ITAMBOX_DB_USER", ""),
        "password": os.environ.get("ITAMBOX_DB_PASSWORD", ""),
        "sslmode": os.environ.get("ITAMBOX_DB_SSLMODE", ""),
    }
    conninfo = " ".join(f"{key}={value}" for key, value in params.items() if value not in ("", None))
    return psycopg.connect(conninfo, autocommit=True)


def _registry_digest(version: str) -> str | None:
    """Resolve the published GHCR image index digest for a release tag."""
    tag = version.removeprefix("v")
    scope = "repository:itambox-community/itambox-webapp:pull"
    last_error: Exception | None = None
    digest = ""
    for _attempt in range(3):
        try:
            with urllib.request.urlopen(f"https://ghcr.io/token?scope={scope}", timeout=15) as response:
                token = json.loads(response.read().decode())["token"]
            request = urllib.request.Request(
                f"https://ghcr.io/v2/itambox-community/itambox-webapp/manifests/{tag}",
                method="HEAD",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json",
                    "User-Agent": "itambox-upgrade-fixture-generator/1",
                },
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                digest = response.headers.get("docker-content-digest", "")
            last_error = None
            break
        # broad except: boundary-isolation: registry metadata lookup is optional and falls back to the manifest
        except Exception as exc:
            last_error = exc
    if last_error is not None:
        print(f"warning: unable to resolve GHCR digest for {version}: {last_error}", file=sys.stderr)
        return None
    if _DIGEST_RE.fullmatch(digest) is None:
        print(f"warning: GHCR returned an unexpected digest for {version}: {digest!r}", file=sys.stderr)
        return None
    return f"{PACKAGE_IMAGE}:{tag}@{digest}"


def _dump_lines(data: bytes) -> bytes:
    kept = []
    for line in data.splitlines(keepends=True):
        if line.startswith(_DROP_LINE_PREFIXES):
            continue
        kept.append(line)
    return b"".join(kept)


def _normalize_timestamps(connection, timestamp: str = "2030-01-01T00:00:00+00:00") -> None:
    """Replace generation-time timestamps with one deterministic value.

    Migrations seed reference rows with ``auto_now_add`` and schedule rows
    with a relative ``next_run``. Normalizing every timestamp column makes the
    SQL fixture byte-for-byte reproducible across runs while keeping the seeded
    schedules in the future so the worker smoke stays quiet.
    """
    rows = connection.execute(
        """
        SELECT table_name, column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND data_type IN ('timestamp with time zone', 'timestamp without time zone')
        ORDER BY table_name, column_name
        """
    ).fetchall()
    with connection.transaction():
        for table_name, column_name, data_type in rows:
            table = _text(table_name)
            column = _text(column_name)
            cast = "timestamptz" if _text(data_type) == "timestamp with time zone" else "timestamp"
            value = timestamp if cast == "timestamptz" else timestamp.replace("T", " ").replace("+00:00", "")
            connection.execute(
                f'UPDATE "{table}" SET "{column}" = %s::{cast} WHERE "{column}" IS NOT NULL',
                (value,),
            )


def _normalize_recorder(connection) -> None:
    """Rewrite the migration recorder in a stable order.

    Replacement migrations are recorded in a nondeterministic order that varies
    between runs; sorting by ``(app, name)`` and reassigning the serial ids makes
    the dumped recorder block byte-for-byte reproducible.
    """
    rows = connection.execute("SELECT app, name, applied FROM django_migrations ORDER BY app, name").fetchall()
    with connection.transaction():
        connection.execute("TRUNCATE django_migrations RESTART IDENTITY")
        for app_label, name, applied in rows:
            connection.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES (%s, %s, %s)",
                (_text(app_label), _text(name), applied),
            )


def _generation_for_recorder(connection, baseline_manifest: dict) -> str:
    rows = connection.execute("SELECT app, name FROM django_migrations").fetchall()
    applied = {f"{_text(app)}.{_text(name)}" for app, name in rows}
    first_party_apps = set(baseline_manifest["first_party_apps"])
    applied_fp = {item for item in applied if item.split(".", 1)[0] in first_party_apps}
    replaced = set(baseline_manifest["replaced_ids"])
    matches = [
        state["generation"]
        for state in baseline_manifest["known_release_states"]
        if applied_fp == replaced | set(state["migration_ids"])
    ]
    if len(matches) != 1:
        raise RuntimeError(f"fixture recorder matches {len(matches)} known release states: {matches}")
    return matches[0]


def build_anchor(
    release: str,
    *,
    fixture_dir: Path,
    worktree_root: Path,
    baseline_manifest: dict,
    python_command: list[str],
    pg_dump: str,
) -> dict:
    tag = release
    revision = _run(["git", "-C", str(REPO_ROOT), "rev-parse", f"{tag}^{{commit}}"]).stdout.decode().strip()
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise RuntimeError(f"unexpected revision for {tag}: {revision!r}")
    worktree = worktree_root / release
    dbname = f"itambox_fixture_{release.replace('.', '_').replace('-', '_')}_{os.getpid()}"
    env = _database_env(dbname)
    admin = _admin_connect()
    git_added = False
    try:
        _run(["git", "-C", str(REPO_ROOT), "worktree", "add", "--detach", str(worktree), tag])
        git_added = True
        admin.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
        admin.execute(f'CREATE DATABASE "{dbname}"')
        _run([*python_command, "manage.py", "migrate", "--noinput"], cwd=worktree / "itambox", env=env)
        _run(
            [*python_command, str(HELPERS_DIR / "inject_canaries.py")],
            cwd=REPO_ROOT,
            env=env,
        )
        with psycopg.connect(
            " ".join(
                f"{key}={value}"
                for key, value in {
                    "dbname": dbname,
                    "host": os.environ.get("ITAMBOX_DB_HOST", ""),
                    "port": os.environ.get("ITAMBOX_DB_PORT", ""),
                    "user": os.environ.get("ITAMBOX_DB_USER", ""),
                    "password": os.environ.get("ITAMBOX_DB_PASSWORD", ""),
                    "sslmode": os.environ.get("ITAMBOX_DB_SSLMODE", ""),
                }.items()
                if value
            )
        ) as connection:
            _normalize_timestamps(connection)
            _normalize_recorder(connection)
            generation = _generation_for_recorder(connection, baseline_manifest)
        dump = _run(
            [
                pg_dump,
                "--host",
                os.environ.get("ITAMBOX_DB_HOST", ""),
                "--port",
                os.environ.get("ITAMBOX_DB_PORT", ""),
                "--username",
                os.environ.get("ITAMBOX_DB_USER", ""),
                "--dbname",
                dbname,
                "--no-owner",
                "--no-privileges",
                "--format=plain",
                "--encoding=UTF8",
            ],
            env=env,
        )
        normalized = _dump_lines(dump.stdout)
        compressed = gzip.compress(normalized, compresslevel=9, mtime=0)
        target = fixture_dir / f"{release}.sql.gz"
        target.write_bytes(compressed)
        return {
            "release": release,
            "tag": tag,
            "revision": revision,
            "generation": generation,
            "file": target.name,
            "sha256": sha256_file(target),
            "bytes": len(compressed),
            "source_image": _registry_digest(release),
        }
    finally:
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
        finally:
            admin.close()
        if git_added:
            _run(["git", "-C", str(REPO_ROOT), "worktree", "remove", "--force", str(worktree)])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-dir", type=Path, default=FIXTURE_DIR)
    args = parser.parse_args(argv)
    fixture_dir = args.fixture_dir.resolve()
    fixture_dir.mkdir(parents=True, exist_ok=True)
    baseline_manifest = json.loads(BASELINE_MANIFEST.read_text(encoding="utf-8"))
    if baseline_manifest.get("schema_version") != 2:
        raise SystemExit("migration_baseline_manifest.json must be schema_version 2")
    python_command = [os.environ.get("ITAMBOX_QUALIFICATION_RELEASE_PYTHON", sys.executable)]
    pg_dump = os.environ.get("ITAMBOX_QUALIFICATION_PG_DUMP", "pg_dump")
    if shutil.which(pg_dump) is None and not Path(pg_dump).is_file():
        raise SystemExit(f"pg_dump command not found: {pg_dump}")
    existing_path = fixture_dir / MANIFEST_NAME
    existing = {}
    if existing_path.is_file():
        try:
            existing = {
                entry["release"]: entry for entry in json.loads(existing_path.read_text(encoding="utf-8"))["anchors"]
            }
        except (KeyError, json.JSONDecodeError):
            existing = {}
    worktree_root = Path(tempfile.mkdtemp(prefix="itambox-fixture-worktrees-"))
    anchors = []
    try:
        for release in ANCHORS:
            print(f"== generating {release} ==", flush=True)
            entry = build_anchor(
                release,
                fixture_dir=fixture_dir,
                worktree_root=worktree_root,
                baseline_manifest=baseline_manifest,
                python_command=python_command,
                pg_dump=pg_dump,
            )
            if entry["source_image"] is None and release in existing:
                entry["source_image"] = existing[release].get("source_image")
            anchors.append(entry)
            print(
                f"{release}: generation={entry['generation']} bytes={entry['bytes']} sha256={entry['sha256']}",
                flush=True,
            )
    finally:
        shutil.rmtree(worktree_root, ignore_errors=True)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "canary_spec_version": 1,
        "required_anchors": list(ANCHORS),
        "database_engine": "PostgreSQL 18",
        "anchors": anchors,
    }
    existing_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {existing_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

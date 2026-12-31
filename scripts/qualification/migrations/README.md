# Migration qualification

Historical migration-rehearsal suites moved out of the normal `serial_only`
lane live here. They remain explicitly runnable:

```bash
PYTHONPATH=itambox pytest scripts/qualification/migrations/
```

They are wired into CI when migration files change and during release
qualification. Do not move genuine lock/concurrency coverage into this area.

## Multi-version upgrade qualification

`run-supported-upgrade.sh` drives the automated upgrade qualification for the
published `1.x` schema generations. It restores deterministic, sanitized SQL
fixtures for `v1.0.0`, `v1.0.2`, `v1.2.0`, and `v1.3.1`, upgrades each one to
the candidate checkout with `manage.py startup_migrate --mode=apply` (behind the
PostgreSQL session advisory lock), and verifies every invariant against a fresh
candidate installation:

1. preflight reports `upgrade-ready` (exit `0`) with the expected
   `recognized_origin`;
2. `startup_migrate --mode=apply` applies the pending migrations;
3. a second `startup_migrate --mode=apply` recognizes `current` and applies
   nothing;
4. postflight reports `current`, and `manage.py check --deploy` plus
   `makemigrations --check --dry-run` are green;
5. `capture_schema_evidence` is byte-identical to the fresh `HEAD` database and
   the `django_migrations` recorder matches;
6. the data, encrypted-field, API-token, tenant-isolation and PostgreSQL
   identity-guard canaries survive (`verify_upgrade.py` and
   `capture_recovery_evidence`, checked against the deterministic synthetic
   specification in `upgrade_qualification/canary_spec.py`);
7. the runtime smoke checks `/health/`, a session login and the asset list, and
   starts the `qcluster` worker without tracebacks;
8. the fail-closed negative cases refuse to continue: `v1.0.0-beta.4` and
   `v1.0.0-beta.5` legacy recorders (`unsupported-pre-1-0-state`), an
   interrupted partial migration (`interrupted-or-unreleased-state`), a
   populated database without first-party recorder rows
   (`recorder-missing-on-populated-db`), and `ITAMBOX_AUTO_MIGRATE=False`
   through the container entrypoint on an unmigrated database.

The runner exits `0` and prints `UPGRADE_QUALIFICATION_PASS` only when every
selected anchor and every enabled negative case passes.

```bash
# all four anchors plus the negative cases against the configured database
scripts/qualification/migrations/run-supported-upgrade.sh

# one anchor (for example the PostgreSQL 16 floor matrix cell)
ITAMBOX_QUALIFICATION_ANCHORS="v1.0.0" \
ITAMBOX_QUALIFICATION_NEGATIVE_CASES=0 \
scripts/qualification/migrations/run-supported-upgrade.sh
```

Environment: `ITAMBOX_DB_*` / `PG*` select the PostgreSQL server and
credentials. `ITAMBOX_QUALIFICATION_PSQL`, `ITAMBOX_QUALIFICATION_CREATEDB`,
and `ITAMBOX_QUALIFICATION_DROPDB` override the client commands (for example to
target a container-hosted PostgreSQL). `ITAMBOX_QUALIFICATION_PYTHON`
overrides the candidate Python command; the default is
`uv run --locked --group dev python`. Evidence (command logs, schema and
recovery evidence, recorder diffs) is written below
`ITAMBOX_QUALIFICATION_EVIDENCE` (default: a fresh temp directory).

The test suite runs on two PostgreSQL majors in CI and the release gate:
`v1.0.0`, `v1.0.2`, `v1.2.0`, and `v1.3.1` to `HEAD` on PostgreSQL 18, plus
`v1.0.0` to `HEAD` on PostgreSQL 16.

### Fixtures and generator

The plain-SQL snapshots live in `scripts/qualification/fixtures/` and are
pinned by SHA-256 and byte size in
`scripts/qualification/fixtures/manifest.json`. They contain only migration
reference data and the fixed synthetic canary dataset; no production data or
plaintext credentials are stored. Encrypted canary columns hold pre-computed
ciphertexts under the synthetic qualification keyring, so regenerated fixtures
are byte-for-byte reproducible.

`scripts/qualification/generate_upgrade_fixtures.py` regenerates the snapshots
from the exact published Git tags (`v1.0.0`, `v1.0.2`, `v1.2.0`, `v1.3.1`):
each anchor is checked out in a clean worktree, migrated on a fresh PostgreSQL
18 database, seeded with the synthetic canaries, and dumped with a normalized
plain-SQL `pg_dump` stream (gzip `-9`, stable metadata, and a fixed timestamp normalization for migration-seeded rows). The generator records
the tag revision, schema generation, SHA-256, byte size, and digest-pinned
GHCR source image per anchor, and verifies the fixture manifest with
`upgrade_qualification/fixture_manifest.py check`.

### Container-to-container qualification

`run-container-upgrade.sh` is the release-workflow companion for the immediate
predecessor. It restores the `v1.3.1` fixture into a disposable PostgreSQL 18
container, verifies the digest-pinned published predecessor image accepts the
database, starts the candidate image through its real entrypoint with
`ITAMBOX_AUTO_MIGRATE=True`, checks `/health/`, confirms the follow-up
`migrate` command is an idempotent no-op, and verifies postflight `current`.

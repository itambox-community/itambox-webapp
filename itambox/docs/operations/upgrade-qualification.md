# Upgrade qualification

ITAMbox qualifies `1.x` upgrades with a **two-tier model** aligned with the
[upgrade policy](../policies/upgrade.md):

1. **Automated multi-version qualification (CI and blocking release gate):**
   restores deterministic, sanitized SQL snapshots of published `1.x` schema
   generations and upgrades every anchor to `HEAD` on PostgreSQL 18, tests the
   `v1.0.0` floor on PostgreSQL 16, and executes a digest-pinned
   container-to-container upgrade from the previous published image to the
   candidate image through the real container entrypoint.
2. **Focused manual [recovery qualification drill](recovery-drill.md):**
   executed for high-risk releases (encryption/keyring/token-pepper changes,
   storage/media layout changes, PostgreSQL major-version transitions, or a
   required upgrade checkpoint) and periodic resilience checks.

Automated qualification proves that restored predecessor databases across the
supported `1.x` floor move cleanly to the candidate through `startup_migrate`,
preserve schema parity and protected canaries, reject invalid states
fail-closed, and serve requests afterwards. It does not replace testing against
a copy of your own production database when planning a high-risk upgrade.

## Tier 1: Automated multi-version qualification

### CI and release-gate matrix

| Gate | Workflow / Job | Runner script | Coverage |
|---|---|---|---|
| **Pull requests, merge queue, `main`, dispatch** | `.github/workflows/ci.yml` — `Upgrade qualification` (`upgrade-qualification`) | `scripts/qualification/migrations/run-supported-upgrade.sh` | Path-scoped on PRs/merge queue (migrations, preflight/manifest, `startup.py`, entrypoint/Compose/Dockerfile, qualification scripts/fixtures); always runs on `main` and `workflow_dispatch`. Tests `v1.0.0`, `v1.0.2`, `v1.2.0`, `v1.3.1` → `HEAD` + negative cases on PostgreSQL 18, plus `v1.0.0` → `HEAD` on PostgreSQL 16. |
| **Blocking release gate (SQL matrix)** | `.github/workflows/release.yml` — `Upgrade qualification (release matrix)` (`upgrade-qualification`) | `scripts/qualification/migrations/run-supported-upgrade.sh` | Blocking prerequisite of `prepare-release`. Runs the full four-anchor PostgreSQL 18 matrix with fail-closed negative cases and the PostgreSQL 16 `v1.0.0` floor. |
| **Blocking release gate (container-to-container)** | `.github/workflows/release.yml` — `Upgrade qualification (container-to-container)` (`upgrade-qualification-container`) | `scripts/qualification/migrations/run-container-upgrade.sh` | Blocking prerequisite of `prepare-release`. Restores the `v1.3.1` fixture into PostgreSQL 18, verifies the digest-pinned published predecessor image (`ghcr.io/itambox-community/itambox-webapp:1.3.1@sha256:c61a59a3f212c668dd3c8ffeb03557b8cb47473de4ebf9d17cbe1b8226369401`), starts the candidate image with `ITAMBOX_AUTO_MIGRATE=True`, verifies `/health/`, confirms a follow-up `migrate` command is an idempotent no-op, and asserts postflight `current`. |
| **Container startup & concurrency smoke** | `.github/workflows/docker-smoke.yml` — `Docker Compose Smoke Test` | `scripts/docker-smoke-test.sh` | Verifies official Compose `migrate` one-shot service wiring, concurrent `2x app + 1x worker` startup serialization behind the PostgreSQL advisory lock, fail-closed abort behavior (dependent `app`/`worker` remain stopped if `migrate` fails), and compatible plugin migration handling. |

### Fixture inventory

Deterministic, sanitized plain-SQL snapshots live under
`scripts/qualification/fixtures/` and are pinned by SHA-256, byte size, exact
Git tag revision, schema generation, and digest-pinned GHCR image in
`scripts/qualification/fixtures/manifest.json` (checked by
`scripts/qualification/migrations/upgrade_qualification/fixture_manifest.py` and
`scripts/release_policy.py`):

| Anchor tag | Schema generation | Fixture file | Scope |
|---|---|---|---|
| `v1.0.0` | `1.0.0` | `v1.0.0.sql.gz` | Official `1.x` upgrade floor (tested on PostgreSQL 18 and PostgreSQL 16) |
| `v1.0.2` | `1.0.2` | `v1.0.2.sql.gz` | Post-event-backfill / import-preview generation (PostgreSQL 18) |
| `v1.2.0` | `1.2.0` | `v1.2.0.sql.gz` | Post-`MANAGEMENT_LIBRARY` retirement generation (PostgreSQL 18) |
| `v1.3.1` | `1.2.0` | `v1.3.1.sql.gz` | Immediate pre-`1.4.0` release line (PostgreSQL 18 + container-to-container gate) |

Fixtures contain only migration reference data and the deterministic synthetic
canary dataset (`scripts/qualification/migrations/upgrade_qualification/canary_spec.py`),
with pre-computed ciphertexts under the synthetic qualification keyring and no
production data or plaintext credentials. Snapshots are regenerated from exact
published Git tags with `scripts/qualification/generate_upgrade_fixtures.py`.

### Invariants checked on every anchor

`scripts/qualification/migrations/run-supported-upgrade.sh` emits
`UPGRADE_QUALIFICATION_PASS` (exit `0`) only when every selected anchor and
every enabled negative case satisfies all of the following:

1. **Preflight v2 (`--mode=upgrade`):** reports `upgrade-ready` (exit `0`) with
   the expected `recognized_origin` and pending migration set.
2. **Lock-protected migration:** `manage.py startup_migrate --mode=apply`
   acquires the PostgreSQL session advisory lock and applies all pending
   migrations cleanly.
3. **Idempotency:** a second `manage.py startup_migrate --mode=apply`
   recognizes `current` with an empty migration plan and applies nothing.
4. **Postflight and Django checks:** `migration_baseline_preflight --mode=postflight`
   reports `current` (exit `0`), `manage.py check --deploy` passes, and
   `manage.py makemigrations --check --dry-run` detects no model drift.
5. **Semantic schema parity:** `manage.py capture_schema_evidence` output is
   byte-identical to a fresh candidate installation on `HEAD`, and the
   `django_migrations` recorder matches.
6. **Canary preservation:** data rows, encrypted fields (license key, SMTP
   password, webhook secret), API token verification, tenant isolation, and
   PostgreSQL Asset Type identity-guard triggers survive (`verify_upgrade.py`
   and `capture_recovery_evidence`).
7. **Runtime smoke:** `/health/` returns HTTP `200`, session login and the
   asset list succeed, and the `qcluster` worker starts without tracebacks.
8. **Fail-closed negative cases:** the runner verifies non-zero refusal for:
   - `v1.0.0-beta.4` and `v1.0.0-beta.5` legacy recorders (`unsupported-pre-1-0-state`),
   - an interrupted partial multi-app migration (`interrupted-or-unreleased-state`),
   - a populated database missing first-party recorder rows
     (`recorder-missing-on-populated-db`), and
   - starting the container entrypoint with `ITAMBOX_AUTO_MIGRATE=False` against
     an unmigrated database (`startup_migrate --mode=verify` fails closed before
     Gunicorn binds).

### Running locally

```bash
# Run all four anchors plus fail-closed negative cases against a configured PostgreSQL instance
scripts/qualification/migrations/run-supported-upgrade.sh

# Run a single anchor (for example the v1.0.0 floor on PostgreSQL 16)
ITAMBOX_QUALIFICATION_ANCHORS="v1.0.0" \
ITAMBOX_QUALIFICATION_NEGATIVE_CASES=0 \
scripts/qualification/migrations/run-supported-upgrade.sh
```

See `scripts/qualification/migrations/README.md` for environment variables
(`ITAMBOX_DB_*` / `PG*`, `ITAMBOX_QUALIFICATION_EVIDENCE`, and container-mode
overrides).

## Tier 2: Focused manual recovery drill

For regular additive `1.x` releases, Tier 1 replaces ad-hoc manual single-hop
rehearsals. Execute the full manual
[recovery qualification drill](recovery-drill.md) whenever a release introduces
high-risk recovery surface changes — encryption/keyring/token-pepper changes,
storage/media layout changes, PostgreSQL major-version transitions, or a
`required_checkpoint` — as well as during scheduled quarterly resilience
drills.

---

## `v1.4.0` qualification record

`v1.4.0` ships the automated multi-version qualification model introduced in
this release. Qualification evidence for the final release candidate (pull
request #1313):

- **Automated multi-version gate (blocking CI and Release workflows):** on
  PostgreSQL 18 the manifest fixtures `v1.0.0`, `v1.0.2`, `v1.2.0` and
  `v1.3.1` upgrade to `1.4.0` through `startup_migrate`, pass idempotency,
  postflight, schema-parity, canary-preservation and runtime-smoke checks,
  and satisfy the fail-closed negative cases; the `v1.0.0` floor also passes
  on PostgreSQL 16. The Release workflow's digest-pinned
  container-to-container gate upgrades the published `v1.3.1` image
  (`ghcr.io/itambox-community/itambox-webapp@sha256:c61a59a3f212c668dd3c8ffeb03557b8cb47473de4ebf9d17cbe1b8226369401`)
  to the candidate image with `ITAMBOX_AUTO_MIGRATE=True`, confirms `/health/`,
  a follow-up `migrate` command as an idempotent no-op, and postflight
  `current`.

### Early restored-database verification of the seven migrations

Before the multi-version qualification work was merged, an early `1.4.0`
release-preparation candidate at
`759a98c3484f4b3df16206c3518dfd6f88150bce` (base
`e503aa3f1e13c37796c5c41c179d2ea138dde31d`) was verified on an isolated
Compose stack from a restored synthetic `v1.3.1` PostgreSQL 18 dump:
`migration_baseline_preflight --format=json` reported
`partial-post-transition-state` with exactly the seven expected missing
migrations (`assets.0010_assetdiscoverylink`,
`core.0006_tenantintegrationconfig_tenantlogindomain_and_more`,
`extras.0009_event_facts`, `extras.0010_webhook_payload_snapshots`,
`extras.0011_webhook_payload_formats`,
`inventory.0003_normalize_component_specs`,
`users.0003_useraccountsecuritypermission`), `manage.py migrate --noinput`
applied them cleanly, postflight returned `current-normalized-baseline`,
`manage.py check` and `eventrule_withdrawn_report` passed, row counts and
encrypted-field fingerprints were unchanged, non-object component specs
normalised to `{}`, and a restore-first rollback to `v1.3.1` passed. This
single-hop run is retained for audit; the authoritative qualification of the
final `1.4.0` candidate is the automated multi-version gate above.

---

## Historical single-hop qualification archive (pre-1.4.0)

Before the automated multi-version qualification matrix was introduced in
`1.4.0`, qualification runs were recorded manually per release pair. The
historical records below are retained for audit continuity.

| Target | Origin | Qualified on | Result |
|---|---|---|---|
| `v1.0.0` | `v1.0.0-rc.2` | 2026-11-13 | Passed |
| `v1.0.2` | `v1.0.1` | 2026-11-16 | Passed (restored-dump drill) |
| `v1.0.3` | `v1.0.2` | 2026-11-18 | Passed (final-candidate restored-dump check) |

### Plugin lifecycle rehearsal on pre-release revisions (`#873`, `#874`, `#877`)

**Scope:** Exercised plugin lifecycle behavior on two pre-release revisions
(`1ad9e63f6e9d71cb5c4e0e74d6c830b6718d4737`, runtime version `1.1.2`, and
`72baa9ddd34d9bb67102fca0270714af8c0cf7f6`, runtime version `1.1.1`) using
`itambox-plugin-reference==0.2.0` (`>=1.1,<1.3`) and `0.1.0` (`>=1.0,<1.1`) on
isolated Compose project `itambox-qual-plugins-12` (PostgreSQL 18, Valkey 9).
This was a plugin lifecycle rehearsal rather than a published-tag upgrade pair.

| Phase | Verification | Result |
|---|---|---|
| Pre-flight skip (`#874`) | `plugins --check --format json` with `0.1.0` (`>=1.0,<1.1`) | exit `0`, `outcome: skipped`; `/health/` `plugins: skipped` |
| Pre-flight abort (`#874`) | `plugins --check` with missing required `display_label` | exit `1`, `would abort startup` (`resolve`), no secret leaked |
| Install & upgrade (`#873`) | Install `0.2.0` (`0001_initial`, `0002_referenceentry_notes`), move to target | `plugins --check` exit `0`, `/health/` `plugins: ok`, REST/GraphQL/UI/panel verified, row count `2` |
| Disable & re-enable (`#873`) | Clear `ITAMBOX_PLUGINS`, restart, then restore | clean start with orphan report (`tables`, `content_types`, `migrations`), row count stayed `2`; re-enable restored all extension points |
| Restore-first rollback (`#877`) | `pg_restore --no-owner --no-privileges` into clean DB, start origin image | `plugins --check` exit `0`, `/health/` `plugins: ok`, row count `2` verified |

### `v1.0.3` from `v1.0.2`

- **Target:** `release/1.0.3` at `cab19e08b510540521c81d5d692cf8c165478ef2`.
- **Origin:** `ghcr.io/itambox-community/itambox-webapp@sha256:3a4836a6bf17c4bc100d4d18397865ffd22e4cb1758a517c7830929a34188a80`
  (`v1.0.2`, revision `0ab2fe6159afd9584c124418d1dab16b5697d5bd`), synthetic
  custom dump sha256 `d01296cfe11423279f2bda1b3eafa69f2f4fe028bd3a707731ea62bd50f00a95`.
- **Result:** Restored on PostgreSQL 18; `migrate --noinput` (`No migrations to apply`),
  `check`, `makemigrations --check --dry-run`, login (`302`), asset list (`200`),
  `/health/` (`200`), `qcluster`, restore-first rollback, and re-upgrade all passed.

### `v1.0.2` from `v1.0.1`

- **Target:** `v1.0.2` (`0ab2fe6159afd9584c124418d1dab16b5697d5bd`,
  `ghcr.io/itambox-community/itambox-webapp@sha256:3a4836a6bf17c4bc100d4d18397865ffd22e4cb1758a517c7830929a34188a80`).
- **Origin:** `v1.0.1` (`16aa796d261f008408307e103b0f9223e1cdc0f0`,
  `ghcr.io/itambox-community/itambox-webapp@sha256:b7ed967fe9958d4d3e1e6b6eb285b4837bcfb065dcedc7cd5e8dd32b350eb171`),
  synthetic demo dump sha256 `e3efee1e4d910f16d26395077f594fae8f9975d813e2907792ab1b7048d845e9`
  (825 assets, 13 tenants, plus four synthetic legacy outbox events).
- **Result:** Applied `core.0005_import_preview` and
  `extras.0007_backfill_event_tenant`; direct/indirect tenant-anchored events
  reconstructed and processed, global manufacturer event stayed global, and
  orphaned asset event marked `dead` with `outbox.backfill_unassigned`.
  Restore-first rollback and re-upgrade both passed.

### `v1.0.0` from `v1.0.0-rc.2`

- **Target:** `v1.0.0` (`c3f21297616e8f4c015efeb33074700ac7db8d66`,
  `ghcr.io/itambox-community/itambox-webapp@sha256:93ee2f30ed0c1093ce715e495241d2d153242f1460a22eb3c7c02d30e7629280`).
- **Origin:** `v1.0.0-rc.2` synthetic custom dump sha256
  `c94c4280961ffc250ed3656b8e5d6ef4a1ed100c6ce19c8affb08948aeab37ea`.
- **Result:** Restored on PostgreSQL 18 via
  [Path A in the upgrade runbook](upgrades.md#path-a-logical-dump-and-restore-recommended);
  all checks, `/health/`, login, asset list, and `qcluster` passed with matching
  row counts (474 migrations, 825 assets, 13 tenants, 52 users).

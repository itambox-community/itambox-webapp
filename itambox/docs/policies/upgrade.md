# Upgrade policy for 1.x

This page states which `1.x` upgrades are supported, what you do before you
start, how container startup migration guards enforce safe transitions, and how
a failed upgrade is undone. The step-by-step procedures are in
[Updating a deployment](../operations/upgrades.md); this policy states the rules
those procedures serve (governed by Architecture Decision Record ADR-0002,
*Multi-version 1.x upgrades and lock-protected container auto-migration*).

## Supported upgrade paths

- **Direct multi-version upgrades across `1.x` (floor: `v1.0.0`).** Any intact
  published ITAMbox `1.x` installation starting from **`v1.0.0`** may upgrade
  directly to any later `1.y.z` release. Skipping intermediate patch and minor
  releases is officially supported unless a target release declares a required
  upgrade checkpoint (see [Exceptions](#exceptions) below).
- **Pre-1.0 prereleases are outside the direct `1.x` floor.** Starting with
  `1.4.0`, `v1.0.0` is the sole official `1.x` upgrade floor and legacy
  `v1.0.0-beta.5` preflight recognition is retired. Operators still running
  `v1.0.0-beta.5` must upgrade first to `v1.0.0` (or `v1.3.1`), verify that
  installation, and then upgrade directly to `1.4.0` or later. Earlier
  prereleases (`v1.0.0-alpha.*`, `v1.0.0-beta.1` through `v1.0.0-beta.4`) are
  not supported origins.
- **Arbitrary revisions are not supported origins.** Development snapshots of
  `main`, unreleased feature branches, and databases modified outside the
  official migration path are rejected fail-closed by the migration preflight
  instead of rewriting migration history.
- **Automated multi-version qualification.** Every `1.x` release is qualified
  automatically across the published `1.x` schema generations on PostgreSQL 18
  and the `v1.0.0` floor on PostgreSQL 16, together with a digest-pinned
  container-to-container upgrade check from the previous published release; see
  the [upgrade qualification record](../operations/upgrade-qualification.md).
- **Support policy versus upgrade policy.** Supporting a direct upgrade from
  `v1.0.0` does **not** extend bug-fix or security support to older minor lines.
  As defined in the [support policy](support.md), regular fixes ship only for
  the current stable minor line, and security fixes target only the latest
  published release. Multi-version upgrades exist so deployments on older `1.x`
  releases can move directly onto the current supported release without
  stepping through every intermediate version.

### Migration discipline behind multi-version upgrades

Direct `1.x` upgrades rely on invariants enforced continuously in CI
(`scripts/migration_audit.py`) and in the runtime preflight manifest
(`itambox/core/migration_baseline_manifest.json`, `schema_version: 2`):

- Released `1.x` migrations are strictly additive and never destructively
  squashed, deleted, or rewritten in place.
- Data migrations (`RunPython`) operate exclusively on historical ORM models
  via `apps.get_model()`. A static AST guard rejects live first-party model or
  service imports in `itambox/*/migrations/[0-9]*.py`.
- Migrations never depend on an intermediate web/worker boot or an intermediate
  `post_migrate` run between releases.
- Each release that introduces new first-party migrations registers its schema
  generation leaf set in `known_release_states` so the preflight can distinguish
  an intact earlier `1.x` release from an interrupted or corrupted upgrade.

## Exceptions

Two narrow exception classes sit outside the automatic multi-version `1.x`
upgrade path:

1. **Infrastructure major-version upgrades.** Upgrading an underlying
   infrastructure service — in particular a PostgreSQL major version such as
   PostgreSQL 16 to 18 — is always a separate operation from an ITAMbox
   application upgrade. Never combine them in the same maintenance step; see
   [PostgreSQL major versions](#postgresql-major-versions).
2. **Required upgrade checkpoints (`required_checkpoints`).** If a future `1.x`
   release introduces a data or schema transition that cannot be expressed
   safely across an arbitrary multi-version jump, the project may designate an
   intermediate release as a required checkpoint. Adding a checkpoint requires
   a reviewed Architecture Decision Record (ADR), maintainer approval, and a
   machine-enforced entry in `required_checkpoints` inside
   `itambox/core/migration_baseline_manifest.json`. When a checkpoint applies,
   `migration_baseline_preflight` and `startup_migrate` refuse to skip it
   (`checkpoint-required`, exit `1`) and direct the operator to install the
   named checkpoint release first. No required checkpoints are currently active
   (`required_checkpoints: []`).

## Before you upgrade

Do all of the following before changing a running deployment:

1. **Select an exact target**: a release tag together with its image digest or
   full Git SHA. Do not track a moving branch or an unpinned mutable tag.
2. **Read the changelog and cumulative upgrade notes.** Review `CHANGELOG.md`
   and the [Cumulative upgrade notes](../operations/upgrades.md#cumulative-upgrade-notes)
   for **every** release between your current version and the target, including
   any configuration changes, removed settings, or one-time behavioral
   transitions.
3. **Record the rollback point**: the currently running revision or image
   digest and the exact `db.image` reference.
4. **Take the complete backup set and verify it can be read.** The set is the
   database dump, the media archive, and the runtime secrets and encryption
   keys (`.env`, `ITAMBOX_SECRET_KEY`, `ITAMBOX_FIELD_ENCRYPTION_KEYS`,
   `ITAMBOX_API_TOKEN_PEPPERS`), taken together, as defined in
   [Backup and restore](../operations/backup-restore.md). Automated container
   migrations do not relax backup requirements; a database dump without matching
   secrets and media is not a rollback source.
5. **Plan a maintenance window and stop writers first.** Stop `app` and `worker`
   before applying migrations. Migrations are not guaranteed to be compatible
   with the old application code while DDL runs.
6. **Rely on fail-closed preflight and startup verification.** Both the
   one-shot Compose `migrate` service and standalone container auto-migration
   run `manage.py startup_migrate --mode=apply`, which executes Preflight v2
   (`--mode=upgrade`), acquires a PostgreSQL session advisory lock, applies
   pending migrations (including compatible plugins), and verifies postflight
   (`--mode=postflight`, state `current`) with zero pending migrations before
   `app` or `worker` starts. You can also run
   `manage.py migration_baseline_preflight --mode=upgrade --format=json` ahead
   of the window as a read-only check. Any unrecognized, interrupted,
   pre-1.0, or checkpoint-blocked state fails closed (exit `1`) and is a stop
   condition: restore the verified predecessor and investigate; never force a
   migration with `--fake`.
7. **Rehearse high-risk releases on a restored copy.** When a release changes
   field encryption/keyrings/token peppers, storage/media layout, PostgreSQL
   major versions, or introduces a required checkpoint, rehearse on an isolated
   copy first using the
   [recovery qualification drill](../operations/recovery-drill.md).

## Rollback

!!! warning "Rollback is restore-first"
    Do not assume a migration can be reversed. A migration may be irreversible,
    or may discard data when reversed. Once a migration has started, a code-only
    rollback is not a rollback.

To roll back a failed or unwanted upgrade:

1. Stop the application and the worker. Do not admit traffic.
2. Restore the retained predecessor image, or check out and rebuild the recorded
   predecessor revision. A rebuild is not necessarily byte-identical when base
   images or ranged dependencies have moved, which is why you record the image
   digest.
3. Restore the matching database, media, and secrets from the pre-upgrade backup
   set, into clean storage.
4. Start the predecessor and verify login, attachments, encrypted fields, and
   background processing.

Consequences you accept when you roll back:

- Data written after the backup was taken is lost. Export what you need first.
- If the target release changed security behavior, the predecessor may not be a
  security-equivalent rollback. The changelog and upgrade guide say so for the
  releases where it applies.
- Return to the predecessor only together with the restored backup, unless that
  specific migration is documented as reversible and you reverse it deliberately
  with the predecessor code in place.

If the upgrade fails before any migration ran (for example, stopped by the
read-only preflight before `migrate` started), returning to the previous
revision may be sufficient. If you cannot tell whether a migration started,
treat it as started: a missing recorder row never proves that no schema or data
change occurred.

## PostgreSQL major versions

!!! danger "Changing the database image tag is not an upgrade"
    A new PostgreSQL major version does not read the old cluster's files. The
    stack can start an empty database that reports healthy while your data sits
    untouched in the old volume. Read
    [Major-version database upgrade](../operations/upgrades.md#major-version-database-upgrade-bundled-postgresql-16-to-18)
    before touching the database image.

- **Supported majors are 16 and 18**, as stated in the
  [installation guide](../operations/installation.md). The bundled stack and the
  primary test lanes run 18; a compatibility lane and the `v1.0.0` upgrade
  qualification floor keep 16 under test. Any other major is unsupported.
- **A PostgreSQL major-version change is a separate operation from an application
  upgrade.** Do not combine them. Complete and verify one, then start the other.
- **Move the data through PostgreSQL itself**, by logical dump and restore or by
  `pg_upgrade`, as set out in the upgrade guide.
- **Keep the old cluster untouched until the new one is verified.** It is the
  fastest rollback.
- The application requires the `btree_gist` and `pg_trgm` extensions. An
  externally managed database must provide them.
- When a release changes the supported PostgreSQL majors, its changelog says so.
  Until you perform the database operation yourself, your database stays on the
  major it already runs.

## What an upgrade is not

- Not a guarantee that every migration is reversible.
- Not a promise that pre-1.0 prereleases or arbitrary unreleased `main`
  snapshots can reach a `1.x` release directly.
- Not a combined PostgreSQL major-version migration.
- Not a substitute for a verified backup. The project cannot recover a
  deployment that has none.

## Related

- [Support policy](support.md)
- [Compatibility policy](compatibility.md)
- [Updating a deployment](../operations/upgrades.md)
- [Upgrade qualification record](../operations/upgrade-qualification.md)
- [Recovery qualification drill](../operations/recovery-drill.md)

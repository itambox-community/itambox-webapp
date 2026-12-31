# Updating a deployment

ITAMbox ships as source and as an official multi-platform container image
published with each tagged release
(`ghcr.io/itambox-community/itambox-webapp:<version>`).

Starting with `1.4.0`, ITAMbox supports **direct multi-version `1.x` upgrades**
from any intact published release at or above the **`v1.0.0` floor** to any
later `1.y.z` release — skipping intermediate patch and minor versions is
officially supported unless a target release declares a machine-enforced
`required_checkpoint` (currently none). Every `1.x` release is qualified
automatically across the published `1.x` schema generations in CI and the
blocking release gate; see the
[upgrade policy](../policies/upgrade.md) and
[upgrade qualification record](upgrade-qualification.md).

!!! warning "Upgrading from `v1.0.0-beta.5` or earlier prereleases"
    Starting with `1.4.0`, `v1.0.0` is the sole official `1.x` upgrade floor
    and legacy `v1.0.0-beta.5` preflight recognition is retired. If you are
    still running `v1.0.0-beta.5`, upgrade first to **`v1.0.0`** (or
    **`v1.3.1`**), verify the deployment, and then upgrade directly to
    `1.4.0+`. Earlier prereleases (`v1.0.0-alpha.*`, `v1.0.0-beta.1` through
    `v1.0.0-beta.4`) and arbitrary unreleased `main` snapshots are not
    supported upgrade origins.

!!! danger "Do not combine an application upgrade with a PostgreSQL major-version change"
    Changing the PostgreSQL image tag (for example from PostgreSQL 16 to 18) is
    **not** an upgrade — PostgreSQL 18 cannot read a PostgreSQL 16 cluster
    directory and will initialize an empty database instead. Keep application
    upgrades and PostgreSQL major-version upgrades strictly separate; read
    [Major-version database upgrade (bundled PostgreSQL 16 to 18)](#major-version-database-upgrade-bundled-postgresql-16-to-18)
    before touching `db.image`.

---

## Standard production upgrade (Docker Compose)

The official `docker-compose.yml` uses a dedicated one-shot **`migrate`**
service (`restart: "no"`, `command: ["migrate"]`) that runs
`manage.py startup_migrate --mode=apply` once before `app` and `worker` start
(`depends_on: migrate: condition: service_completed_successfully`). `app` runs
with `ITAMBOX_AUTO_MIGRATE=False` (read-only readiness guard `--mode=verify`),
and `worker` runs `--mode=wait` (never executes DDL).

Before starting, review the
[Cumulative upgrade notes](#cumulative-upgrade-notes) and `CHANGELOG.md` for
every release between your current version and the target, and record your
rollback point (`docker compose images` / `git rev-parse HEAD` and `db.image`).

### Step 1 — Take and verify a complete pre-upgrade backup

Back up the **PostgreSQL database, uploaded media, and `.env` / runtime keys**
(`ITAMBOX_SECRET_KEY`, `ITAMBOX_FIELD_ENCRYPTION_KEYS`,
`ITAMBOX_API_TOKEN_PEPPERS`) as one unit and verify the backup can be read; see
[Backup and restore](backup-restore.md). Automated container migrations do not
relax backup requirements: restore-first rollback remains mandatory if an
upgrade fails.

### Step 2 — Stop application and worker writers

Stop `app` and `worker` so no older application code writes to the database
while schema migrations run:

```bash
docker compose stop app worker
```

Optional read-only dry check before updating images (no manual expected-ID list
required):

```bash
docker compose run --rm -T app python manage.py migration_baseline_preflight --mode=upgrade --format=json
```

### Step 3 — Update the pinned release and start the stack

Update your pinned image tag/digest (or, for a source-built deployment, check
out the reviewed tag/commit and rebuild), then bring the stack up:

```bash
# Image-based deployment: update the pinned tag/digest in your Compose file / .env, then pull:
docker compose pull

# Source-built deployment (alternative to `docker compose pull`):
# git fetch origin && git checkout --detach '<reviewed-tag-or-full-sha>'
# docker compose build --pull

docker compose up -d
```

What happens automatically during `docker compose up -d`:

1. `db` and `valkey` report healthy.
2. The one-shot `migrate` service runs `manage.py startup_migrate --mode=apply`:
   acquires the PostgreSQL session advisory lock, runs Preflight v2
   (`--mode=upgrade`), applies pending first-party and compatible-plugin
   migrations (`migrate --noinput`), verifies postflight (`--mode=postflight`,
   state `current`) with zero pending migrations across all installed apps, and
   exits `0`. If any check fails, `migrate` exits non-zero without crash-looping
   (`restart: "no"`), and Compose refuses to start `app` or `worker`.
3. `app` starts, passes its read-only `--mode=verify` guard, and binds port
   `8000`. `worker` passes `--mode=wait` and starts `qcluster`.

Verify the running stack:

```bash
docker compose ps
docker compose logs --tail=100 migrate app worker
curl -I https://itam.example.com/health/
```

`collectstatic` and Python bytecode compilation run during image build, so no
post-deployment static collection step is needed.

---

## Standalone `docker run`, existing Compose stacks, and opt-out

Container startup routing in `/app/entrypoint.sh` supports deployments that do
not use the official `docker-compose.yml` `migrate` service:

- **Container image default (`ITAMBOX_AUTO_MIGRATE=True` for `web` / `gunicorn`):**
  when `ITAMBOX_AUTO_MIGRATE` is unset (or set to a truthy value: `true`, `1`,
  `t`, `yes`, `y`, `on`, case-insensitive), `web` / `gunicorn` starts execute
  `manage.py startup_migrate --mode=apply` behind the PostgreSQL session
  advisory lock before Gunicorn binds port `8000`. If multiple web replicas
  start concurrently, only the lock holder runs DDL while peer replicas wait up
  to `ITAMBOX_MIGRATE_LOCK_TIMEOUT` (default `300` seconds) and then verify
  `current`. Existing custom Compose stacks that only upgrade the image tag
  therefore auto-migrate safely without manual `manage.py migrate` calls.
- **Worker containers (`worker` / `python manage.py qcluster`):** always run
  `manage.py startup_migrate --mode=wait`. Workers **never** execute DDL. They
  wait up to `ITAMBOX_MIGRATE_LOCK_TIMEOUT` while the advisory lock is held by
  a migrator (or up to a 10-second grace period if the lock is free) and fail
  closed if the schema remains unmigrated.
- **Opting out (`ITAMBOX_AUTO_MIGRATE=False`):** sets `web`/`gunicorn` to the
  fast read-only readiness guard (`manage.py startup_migrate --mode=verify`).
  The web server refuses to bind port `8000` if any migration is pending or the
  database state is invalid. Keep `ITAMBOX_AUTO_MIGRATE=False` when:
  - using the official `docker-compose.yml` (its one-shot `migrate` service
    already runs `--mode=apply` once);
  - running behind **PgBouncer in `transaction` pooling mode** (session
    advisory locks require direct PostgreSQL or PgBouncer `session` pooling);
  - separating **DDL and DML database roles** (run the `migrate` command or
    `python manage.py startup_migrate --mode=apply` explicitly over a direct
    DDL-capable connection before starting `app` and `worker`).
- **One-off admin commands:** any other command passed to the image (such as
  `python manage.py createsuperuser`, `python manage.py check`, or
  `python manage.py migration_baseline_preflight`) passes straight through
  `/app/entrypoint.sh` unchanged with no startup migration side effects.

---

## Cumulative upgrade notes

Review **every row below whose version sits above your current deployment**
(chronologically descending — each row applies to every upgrade *crossing* that
version):

| Crossing version | Operational, configuration, and schema changes | Action required |
|---|---|---|
| **`1.4.0`** | **Removed setting:** `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS` and legacy `REQUISITION_AUTO_APPROVAL_THRESHOLDS` removed (asset requests always require manual approval; stored UI thresholds discarded).<br>**Compose & container startup:** Official `docker-compose.yml` adds the one-shot `migrate` service (`command: ["migrate"]`) with `app` set to `ITAMBOX_AUTO_MIGRATE=False` (`--mode=verify`) and `worker` on `--mode=wait`. Image default for standalone `web`/`gunicorn` is `ITAMBOX_AUTO_MIGRATE=True` (`ITAMBOX_MIGRATE_LOCK_TIMEOUT=300`).<br>**Upgrade floor:** `v1.0.0` is now the sole official `1.x` upgrade floor; legacy `v1.0.0-beta.5` preflight recognition is retired.<br>**Removed legacy surface:** Capability-maturity registry and `manage.py capabilities` removed. | Remove `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS` / `REQUISITION_AUTO_APPROVAL_THRESHOLDS` from `.env`. Update custom Compose files to add the `migrate` service (or rely on `ITAMBOX_AUTO_MIGRATE=True`; set `ITAMBOX_AUTO_MIGRATE=False` behind PgBouncer `transaction` pooling or split DDL/DML roles). Deployments still on `v1.0.0-beta.5` must step through `v1.0.0` or `v1.3.1` first. |
| **`1.3.0`** | **Mandatory Valkey password:** Bundled `docker-compose.yml` fails closed unless `ITAMBOX_VALKEY_PASSWORD` is set in `.env` and wires it into `ITAMBOX_REDIS_URL`.<br>**Explicit proxy-header trust:** `ITAMBOX_TRUST_PROXY_HEADERS` defaults to `False` (`SECURE_PROXY_SSL_HEADER` unset by default). | Set a strong `ITAMBOX_VALKEY_PASSWORD` in `.env` when using the bundled Valkey service. Set `ITAMBOX_TRUST_PROXY_HEADERS=True` **only** when every request reaches ITAMbox through a trusted TLS-terminating proxy that sets/overwrites `X-Forwarded-Proto`. |
| **`1.2.0`** | **Migrations:** Two reversible schema migrations (`assets.0009_remove_library_management_kind`, `extras.0008_remove_library_management_kind`) retire the obsolete `MANAGEMENT_LIBRARY` choice and update the PostgreSQL Asset Type identity guard.<br>**Plugins:** Plugin system (`platform.plugins`) promoted to Stable and always-on (zero plugins configured by default). | Applied automatically by `startup_migrate` / `migrate`. No extra config change unless enabling plugins (`manage.py plugins --check`). |
| **`1.1.1`** | **PostgreSQL driver:** Switched to `psycopg` v3. | Container images include `libpq5` automatically; bare-metal Linux source checkouts require `libpq-dev` installed before `uv sync --locked`. |
| **`1.1.0`** | **Loopback port bind:** Compose publishes `127.0.0.1:8000:8000` by default instead of `0.0.0.0:8000`.<br>**Valkey memory cap:** `--maxmemory 256mb --maxmemory-policy allkeys-lru` (override via `VALKEY_MAXMEMORY`).<br>**Gunicorn & healthchecks:** Honors `WEB_CONCURRENCY` (`3`), `GUNICORN_MAX_REQUESTS` (`1000`), `GUNICORN_MAX_REQUESTS_JITTER` (`100`); `worker` gains a `qcluster` health check. | If your reverse proxy runs on a different host (or port `8000` is intentionally published externally), set `ITAMBOX_BIND_ADDRESS=0.0.0.0` (or a specific interface IP) in `.env` before `docker compose up -d`. |
| **`1.0.2`** | **Migrations:** `core.0005_import_preview` and `extras.0007_backfill_event_tenant` (repairs legacy `tenant_id IS NULL` outbox events; unassignable events are marked `dead` with `outbox.backfill_unassigned`). | Applied automatically. If upgrading from `1.0.0`/`1.0.1` with rule-heavy automation, inspect `dead` outbox rows afterwards (see [1.0.2 event backfill check](#102-event-backfill-check) below). |

### 1.0.2 event backfill check

When upgrading across `1.0.2` (from `1.0.0` or `1.0.1`),
`extras.0007_backfill_event_tenant` reconstructs the tenant of legacy
`tenant_id IS NULL` outbox events where provable and marks unassignable rows
`dead` with `last_error_class="outbox.backfill_unassigned"` (fail-closed, no
rule fired). Review affected rows after the upgrade:

```sql
SELECT last_error_class, count(*)
FROM extras_event
WHERE status = 'dead' AND last_error_class = 'outbox.backfill_unassigned'
GROUP BY 1;
```

`extras.0007` has a no-op reverse; roll back by restoring the pre-upgrade
database backup.

---

## Migration baseline recognition preflight

`manage.py migration_baseline_preflight` (Preflight v2) is a read-only,
fail-closed inspection of first-party `django_migrations` rows (and first-party
application table presence when no recorder rows exist) against
`itambox/core/migration_baseline_manifest.json` (`schema_version: 2`).

`startup_migrate` runs this check automatically before applying migrations and
after migrations finish. You can also run it manually at any time without
maintaining manual expected-migration lists:

```bash
# Before upgrading (exit 0 for current, upgrade-ready, or fresh-database)
docker compose run --rm -T app python manage.py migration_baseline_preflight --mode=upgrade --format=json

# After upgrading (exit 0 only for current)
docker compose run --rm -T app python manage.py migration_baseline_preflight --mode=postflight --format=json
```

Key behaviors:

- **`--mode=upgrade` (default):** exits `0` for `current`, any intact published
  `1.x` schema generation `>= v1.0.0` whose `required_checkpoints` are
  satisfied (`upgrade-ready`, reporting `recognized_origin` and `pending_ids`),
  or a clean empty database (`fresh-database`). Exits `1` for every fail-closed
  state (`unsupported-pre-1-0-state`, `checkpoint-required`,
  `interrupted-or-unreleased-state`, `recorder-missing-on-populated-db`,
  `partial-normalized-baseline`, `mixed-or-unknown-first-party-state`,
  `migration-preflight-manifest-invalid`, `migration-recorder-unavailable`).
- **`--mode=postflight`:** exits `0` **only** for `current`; every other state
  exits `1`.
- **Fail-closed safety:** an interrupted multi-app migration produces
  `interrupted-or-unreleased-state` (exit `1`), never `upgrade-ready`. Do not
  use `migrate --fake` or edit `django_migrations` to bypass a preflight
  refusal; follow [Rollback](#rollback) using your verified pre-upgrade backup.

See [Management Commands](management-commands.md#migration_baseline_preflight)
for the complete state, reason-code, and exit-code reference.

---

## Major-version database upgrade (bundled PostgreSQL 16 to 18)

The bundled `db` service in `docker-compose.yml` runs PostgreSQL 18. The image
lays out its data differently: PostgreSQL 18 builds its cluster in
`/var/lib/postgresql/18/docker` and declares `/var/lib/postgresql` as the image
volume, so the Compose mount moved from `/var/lib/postgresql/data` to
`/var/lib/postgresql`.

**Swapping the image tag of a running stack is not an upgrade.** The 16 image
initialized its cluster in the root of the named volume it was given, while the
18 image only looks for a cluster in `/var/lib/postgresql/18/docker`. Started
against an existing 16 volume, the 18 image does not read those files: it
initializes an empty cluster beside them, the container reports healthy, and the
application then runs against an empty database (`startup_migrate` prints a
prominent `FRESH DATABASE DETECTED` warning banner if started against an empty
volume). Nothing is deleted, but nothing is migrated either. A major-version
change moves the data through PostgreSQL itself, with one of the two paths
below.

Both paths are stop-the-world operations for the application. Keep the 16 volume
untouched until the 18 cluster has been verified: it is the fastest rollback.

### Pre-flight

1. Take and verify a complete [backup](backup-restore.md) of the database, media
   and secrets, and record where the restored-copy check was performed.
2. Record the current revision (`git rev-parse HEAD`), the running image
   (`docker compose images`), the exact `db.image` value, and the full
   tag-and-digest reference of the 16 image you are leaving.
3. Confirm the `btree_gist` and `pg_trgm` extensions on the current cluster.
   They are the only extensions the application needs: `btree_gist` backs the
   asset reservation exclusion constraint, `pg_trgm` the global-search trigram
   indexes (migration `assets.0008_asset_search_trigram_indexes`). The 18 image
   ships `postgresql-contrib`, so a restore or `pg_upgrade` carries both over.
4. Plan the window. Path A needs it for the dump and the restore, path B needs
   the 16 and 18 binaries in one place as well as a hard stop of both clusters.
5. Prepare a **new** named volume for the 18 cluster. Do not reuse `pgdata`
   before the upgrade is verified, and never mount an 18 cluster on the volume
   the 16 cluster still needs.

### Path A: logical dump and restore (recommended)

The bundled stack has one application role and one database, and the 18 image
recreates both from the same `.env` values on first start. That makes a
single-database dump the shortest correct path.

```bash
set -Eeuo pipefail

# 1. Stop writers, keep the 16 database running for the dump.
docker compose stop app worker

# 2. Archive-of-record: the whole cluster (roles, databases, privileges).
docker compose exec -T db sh -c 'pg_dumpall -U "$POSTGRES_USER"' > pre18-cluster.sql

# 3. The application database in a restorable format.
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" --format=custom "$POSTGRES_DB"' \
  > pre18-app.dump
```

Then start an empty 18 cluster on a new volume through an override file, so the
checked-in `docker-compose.yml` keeps describing the default layout:

```yaml
# compose.pg18-volume.yml
services:
  db:
    volumes: !override
      - pgdata18:/var/lib/postgresql

volumes:
  pgdata18:
```

Reference that override for **every** Compose command from this point on. The
reliable way is to export `COMPOSE_FILE`, which makes a bare `docker compose`
resolve both files:

```bash
export COMPOSE_FILE=docker-compose.yml:compose.pg18-volume.yml
docker compose config | grep -A1 'source: pgdata18'   # guard: must print pgdata18
docker compose stop db
docker compose up -d db
docker compose ps db
```

Without that reference Compose falls back to the checked-in file, which mounts
`pgdata`. PostgreSQL 18 then initializes a second, empty cluster on `pgdata`, the
container reports healthy, and the dump below is restored into a cluster the
stack is not using. Re-run `docker compose config` before any start and confirm
that the `db` volume resolves to `pgdata18`.

Wait for the container to report healthy before restoring. The database and role
exist but hold no application objects yet, so restore without ownership and
privilege replay:

```bash
docker compose exec -T db \
  sh -c 'pg_restore -U "$POSTGRES_USER" --dbname="$POSTGRES_DB" --no-owner --no-privileges' \
  < pre18-app.dump
```

If the bundled cluster carried extra roles, databases or cluster-wide settings,
reconcile them from `pre18-cluster.sql` by hand: its `CREATE ROLE` and
`CREATE DATABASE` statements collide with the ones the 18 entrypoint already
created from `.env`. Restoring that file wholesale is only correct into a cluster
whose globals were not initialized from the same values.

After the restore, start the application and complete the verification below.
Keep `COMPOSE_FILE` exported for those commands as well.

### Permanent operation on the 18 volume

The override is not a one-off for the migration window. Every later `docker
compose` invocation for this deployment must resolve it, otherwise the stack
starts on `pgdata` and ignores the migrated cluster. Put the setting in the
deployment `.env` next to the database credentials, which Compose already reads
for its own configuration:

```dotenv
COMPOSE_FILE=docker-compose.yml:compose.pg18-volume.yml
```

Keep `compose.pg18-volume.yml` beside `docker-compose.yml` for the lifetime of
the deployment. The checked-in file keeps describing the fresh-install layout;
the override only names this deployment's volume. If the stack is started by a
wrapper script, a systemd unit or CI, set `COMPOSE_FILE` there instead of relying
on an interactive shell. Removing the override later does not migrate anything
back: the 18 image would initialize an empty cluster on `pgdata` on the next
start.

### Path B: `pg_upgrade` (faster, needs the 16 binaries and share files)

`pg_upgrade` rewrites the physical layout instead of replaying SQL. It is much
faster on a large database, but it has more prerequisites than Path A, and it
stops before writing anything if one of them is wrong:

- the PostgreSQL 16 binaries **and** the matching `/usr/share/postgresql/16`
  tree; the server does not start without its `.bki` and locale files,
- a new 18 cluster initialized with the same locale, encoding and data-checksum
  setting as the 16 cluster,
- a **writable copy** of the 16 data directory. `pg_upgrade` starts the old
  server, which writes `postmaster.pid` into its data directory; a read-only
  mount fails with "could not connect to source postmaster".

The original 16 volume stays untouched and remains the rollback. Adjust every
volume name below to the deployment's actual names (`docker volume ls`).

Record the old cluster's settings first, while the 16 stack is still running:

```bash
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -Atc \
  "select datcollate, datctype, pg_encoding_to_char(encoding) from pg_database where datname = current_database()"'
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -Atc "show data_checksums"'
```

The bundled 16 cluster reports `off` for `data_checksums`, while the 18 image
enables checksums by default. A mismatch aborts the check with "old cluster does
not use data checksums but the new one does", so initialize the target with
`--no-data-checksums` unless the recorded value is `on`.

Stop the stack and extract both 16 trees from the pinned image:

```bash
docker compose stop app worker db

docker create --name pg16-tree postgres:16@sha256:<previous-16-index-digest> true
mkdir -p pg16/lib pg16/share
docker cp pg16-tree:/usr/lib/postgresql/16/. pg16/lib/
docker cp pg16-tree:/usr/share/postgresql/16/. pg16/share/
docker rm pg16-tree
```

Create and initialize the 18 volume, repeating the recorded locale and encoding:

```bash
docker volume create itambox_pgdata18
docker run --rm -v itambox_pgdata18:/var/lib/postgresql \
  postgres:18@sha256:<current-18-index-digest> \
  bash -c 'chown -R postgres:postgres /var/lib/postgresql && gosu postgres initdb \
    -D /var/lib/postgresql/18/docker -U itambox \
    --locale=en_US.utf8 --encoding=UTF8 --no-data-checksums \
    --auth-local=trust --auth-host=scram-sha-256'
```

Copy the 16 data directory into a writable working volume. Size it like the old
volume: the copy doubles the space requirement for the duration of the upgrade.

```bash
docker volume create itambox_pg16work
docker run --rm -v itambox_pgdata:/old:ro -v itambox_pg16work:/work \
  postgres:18@sha256:<current-18-index-digest> \
  bash -c 'cp -a /old/. /work/ && chown -R postgres:postgres /work'
```

Run the compatibility check first, then the same command without `--check`:

```bash
docker run --rm -e PGPASSWORD="${ITAMBOX_DB_PASSWORD:?set ITAMBOX_DB_PASSWORD}" \
  -v itambox_pg16work:/var/lib/postgresql/16/data \
  -v itambox_pgdata18:/var/lib/postgresql \
  -v "$PWD/pg16/lib:/usr/lib/postgresql/16:ro" \
  -v "$PWD/pg16/share:/usr/share/postgresql/16:ro" \
  postgres:18@sha256:<current-18-index-digest> \
  bash -c 'cd /tmp && gosu postgres pg_upgrade \
    --old-bindir=/usr/lib/postgresql/16/bin \
    --new-bindir=/usr/lib/postgresql/18/bin \
    --old-datadir=/var/lib/postgresql/16/data \
    --new-datadir=/var/lib/postgresql/18/docker \
    --old-port=5433 --new-port=5434 \
    --username=itambox --check'
```

`pg_upgrade` starts and stops both clusters itself, so nothing else may listen on
5433 and 5434. It copies by default; `--link` hard-links the files, makes the 16
cluster unusable and removes the fast rollback. The generated
`delete_old_cluster.sh` deletes the working copy, so do not run it while the
original 16 volume is still the rollback.

The upgraded cluster lives at `/var/lib/postgresql/18/docker`, which is exactly
what the `pgdata18:/var/lib/postgresql` mount expects. Start it through the same
`COMPOSE_FILE` override used by Path A, run the statistics refresh the tool
printed, and complete the verification below:

```bash
export COMPOSE_FILE=docker-compose.yml:compose.pg18-volume.yml
docker compose up -d db
docker compose exec -T db vacuumdb -U itambox --all --analyze-in-stages
```

Path B has no Compose-level rollback to the 16 cluster: drop the 18 volume
(`docker volume rm itambox_pgdata18`) and unset `COMPOSE_FILE` before restarting
the 16 stack.

### Verification on the 18 cluster

Run these on both clusters where possible and compare the numbers, not just the
statements. Start with the server and the extension:

```sql
SELECT version();
SELECT extname, extversion FROM pg_extension WHERE extname IN ('btree_gist', 'pg_trgm');
```

Then confirm the object population and the migration recorder:

```sql
SELECT app, count(*) FROM django_migrations GROUP BY app ORDER BY app;
SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace;
SELECT relname, n_live_tup FROM pg_stat_user_tables ORDER BY n_live_tup DESC LIMIT 10;
```

At the application level, from the checkout that matches the 18 stack. These
commands assume `COMPOSE_FILE` still resolves the override (exported in Path A,
or set in `.env`); confirm with `docker compose config` first:

```bash
docker compose run --rm -T app python manage.py migration_baseline_preflight --mode=postflight --format=json
docker compose run --rm -T app python manage.py check
docker compose up -d app worker
docker compose ps
```

`migration_baseline_preflight --mode=postflight` must report `state: current`
and exit `0`, `check` must report no errors, and `/health/` must answer `200`
with `"database": "ok"`. Log in, open the asset list, and confirm that the
reservation overlap constraint still rejects a duplicate reservation before you
drop the 16 volume.

### PostgreSQL rollback

The 16 volume and the 16 image reference recorded in pre-flight are the rollback
source. Because Path A and Path B both wrote only to the new 18 volume, rollback
is a second override plus a restart, and it never touches the 18 cluster:

```bash
cat > compose.pg16-rollback.yml <<'YAML'
services:
  db:
    image: postgres:16@sha256:<previous-16-index-digest>
    volumes: !override
      - pgdata:/var/lib/postgresql/data

volumes:
  pgdata:
YAML

docker compose stop app worker db
export COMPOSE_FILE=docker-compose.yml:compose.pg16-rollback.yml
docker compose up -d
```

Replace the `COMPOSE_FILE` line in `.env` with the rollback value (or remove it
and export it in the shell) so later starts do not drift back to the 18 cluster.
If the upgrade also applied new migrations, restore the pre-upgrade application
revision as well; a schema that the old application does not know is not rolled
back by the volume switch.

Do not point the 16 image at the new volume: the 16 image expects its cluster at
`/var/lib/postgresql/data`, so on the 18 mount it would initialize a second empty
cluster inside the 18 volume and report healthy. If the 16 volume or image
reference is lost, restore the pre-upgrade backup instead and treat the 18
cluster as lost.

Keep the 16 volume until the 18 deployment has served normal traffic for a
release cycle; deleting it is the point at which the upgrade stops being
reversible.

---

## Feature-specific behavioral transitions

### SAML account binding (#1034)

SAML logins no longer resolve an existing account by NameID alone. An assertion
that names an existing account is accepted only when that account has an active
membership in the tenant the login was started for, and superuser and staff
accounts are never signed in through SAML. This is a deliberate behaviour
change: users who previously signed in through a tenant's identity provider
without a membership in that tenant, and superusers or staff who used SAML,
are now refused. Add the missing membership, or use local password login for
administrative accounts, before upgrading. Single-identity-provider deployments
whose users are already members are unaffected.

A tenant can additionally set `SAML_CREATE_UNKNOWN_USER` to `false` in its
`ITAMBOX_TENANT_SAML_CONFIGS` entry to disable just-in-time account creation;
when the key is absent, creation stays enabled. No schema migration is involved.

### OIDC identity binding migration (#454)

The OIDC `(issuer, subject)` binding migration creates schema only. It performs no automatic backfill and never guesses a binding from email, username, UPN, tenant,
or an existing AssetHolder. Existing OIDC users therefore require an explicit
`bind_oidc_identity` operation before they can use the new login path. Until that
binding exists, legacy logins fail closed; they do not silently fall back to the
predecessor resolver.

#### Forward deployment order

1. Export and protect any operator-approved binding plan separately from the
   database backup. Do not derive one automatically from mutable claims.
2. Apply the candidate schema migration (`users.0103_oidcidentity`) while the
   predecessor application is still stopped or controlled. The predecessor does
   not use the new table.
3. Deploy the candidate application code only after the schema migration has
   completed successfully.
4. For every approved existing OIDC user, follow the complete identity-binding
   procedure below. Do not admit OIDC traffic until its dry-run and confirmed
   binding have both been reviewed.
5. Admit OIDC traffic only after the required bindings and a login verification
   have been completed. Unbound legacy users continue to fail closed.

#### Bind each existing OIDC identity

Create an operator-reviewed mapping of the intended ITAMbox User primary key to
the exact identity pair `(issuer, subject)`. Obtain the issuer from the active
tenant's `ITAMBOX_TENANT_OIDC_CONFIGS` entry (`OIDC_OP_ISSUER`) or the global
OIDC configuration actually used by the deployment; it must exactly match a
configured issuer. Obtain `sub` from a successfully verified authentication
response for that user from that issuer, using a trusted IdP/admin source. Do
not infer or match identity by email, username, UPN, tenant label, or an
AssetHolder value, and do not treat unverified token claims as evidence.
Independently confirm that the User primary key identifies the intended
account, and have a second operator review the mapping before applying it.

For each reviewed row, set these shell variables to the exact values from that
approved mapping (quote values so shell metacharacters are not interpreted),
then run the dry-run from the candidate checkout's `itambox/` directory:

```bash
OIDC_USER_ID='<internal-user-primary-key>'
OIDC_ISSUER='<exact-configured-issuer>'
OIDC_SUBJECT='<exact-verified-subject>'
OIDC_OPERATOR_ID='<distinct-operator-user-primary-key>'

python manage.py bind_oidc_identity \
  --user "$OIDC_USER_ID" \
  --issuer "$OIDC_ISSUER" \
  --subject "$OIDC_SUBJECT" \
  --operator "$OIDC_OPERATOR_ID" \
  --dry-run
```

Review the sanitized result and confirm the reviewed mapping still identifies
the intended account. Then repeat the same invocation with `--confirm` instead
of `--dry-run`. The command requires `--user`, `--issuer`, `--subject`, and
exactly one of those modes; the configured issuer is checked, an identity
already bound to another User is rejected, and the optional operator must be a
different User from the target. Do not put raw tokens or secrets in command
arguments or retained logs. Verify the resulting binding and perform an OIDC
login check for the intended account before admitting traffic. Repeat the
reviewed dry-run/confirm process separately for each user; never automate
email-based matching.

#### OIDC rollback and irreversible data loss

Reversing `users.0103_oidcidentity` permanently drops every binding created after
this migration. Reverse does not restore, reconstruct, or preserve those rows;
export them first if they must be recreated. A database backup is the preferred
rollback source. Without an export or backup, all bindings must be manually
recreated through the explicit command after a later forward deployment.

If a schema reverse is unavoidable, stop writers, roll back the application code
to the predecessor first, verify that no candidate code can query
`users_oidcidentity`, and only then reverse the migration. Never leave candidate
code running against a database in which the binding table has already been
dropped. A schema reverse while candidate code is active causes missing-table
failures; a code rollback before schema reverse leaves the table unused but
available for recovery.

The predecessor code is not a security-equivalent rollback: once it is serving,
its email/username claim resolution behavior is reopened. That can relink a
login through mutable claims and is the security consequence of rolling back the
binding code. Treat this as a temporary security regression, keep OIDC traffic
blocked unless explicitly accepted, and redeploy the binding code/schema in the
forward order above as soon as possible.

### Post-upgrade checks for event rules and webhooks

Event rule conditions use the structured version 1 schema documented in
[Event Rule Conditions](../usage/event-rule-conditions.md). Authored legacy
conditions without `"version": 1` remain withdrawn and fail closed: they are
preserved and readable, but the rule will not dispatch until its conditions are
explicitly migrated or cleared. Historical empty `rules` lists remain
unconditional. After upgrading, identify affected rules with:

```bash
docker compose run --rm -T app python manage.py eventrule_withdrawn_report
```

Existing webhook endpoints default to `payload_profile: metadata` and
`payload_format: auto`, preserving the 1.x standard envelope for unrecognized
hosts and the existing host-based chat detection. See
[Webhook Payloads & Chat Adapters](../usage/webhook-payloads-and-chat.md)
and the [Compatibility policy](../policies/compatibility.md).

---

## Rollback

Do not assume a Django migration can be reversed safely. A migration may be
irreversible or may discard data when reversed. The reliable rollback is the
complete pre-update set:

1. Stop the application and worker (`docker compose stop app worker`).
2. Restore the retained previous image, or check out and rebuild the recorded
   previous revision. A rebuild is not necessarily byte-identical when base
   images or ranged dependencies have moved.
3. Restore the matching database, media, and secrets using
   [Backup and restore](backup-restore.md) into clean storage.
4. Start the prior application and verify login, attachments, encrypted fields,
   and background processing.

If you roll back application code while rules contain structured version 1
conditions, releases that predate that schema do not recognize its members and
can treat the document as unconditional instead of failing closed. Clear or
restore those conditions as part of the complete rollback set documented above.

If an update fails before any migration runs (for example, rejected fail-closed
by Preflight v2 before `migrate` executes), returning to the previous revision
may be sufficient. Once a migration starts, use the tested backup-based
rollback unless that specific migration has been reviewed and proven reversible.

## Identifying the deployed revision

`/api/status/`, the login page, and the application footer report version
metadata. This identifies the declared software version, not the exact deployed
Git commit. `/api/status/` follows the deployment's API authentication policy;
use an authenticated browser session or a client that reads credentials from an
approved secret source when authentication is required. Do not place an API
token literally in a command line. Record the source revision separately in the
deployment system:

```bash
git rev-parse HEAD
git status --short
docker compose images
```

Keep the checkout clean and pin the recorded commit so a later rebuild uses the
same source.

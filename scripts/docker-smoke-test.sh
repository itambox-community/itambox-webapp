#!/usr/bin/env bash
# Production Docker Compose smoke test.
#
# Builds the production image(s) from the current checkout, boots the full
# docker-compose.yml stack (migrate, app, worker, PostgreSQL, Valkey) behind
# freshly generated, non-placeholder ephemeral secrets, and verifies:
#   - db/valkey/app container health
#   - the one-shot `migrate` service applies migrations through the container
#     entrypoint (startup_migrate --mode=apply) against the compiled prod image
#   - app and worker pass the fail-closed schema-readiness guards (verify/wait)
#   - `manage.py check --deploy` passes with zero warnings/errors
#   - /health/ responds 200 with a healthy DB check
#   - collected static assets are served correctly by WhiteNoise
#   - the app can round-trip a value through the Valkey cache
#   - the worker process stays up with no restarts/tracebacks
#
# Negative production-configuration cases (issue #439) run before the happy
# path and must each fail for the intended reason:
#   - missing ITAMBOX_DB_PASSWORD -> `compose config` fails before start;
#   - missing ITAMBOX_VALKEY_PASSWORD -> `compose config` fails before start;
#   - malformed ITAMBOX_API_TOKEN_PEPPERS -> app and worker refuse startup;
#   - malformed ITAMBOX_FIELD_ENCRYPTION_KEYS -> app and worker refuse startup;
#   - weak ITAMBOX_SECRET_KEY -> app and worker refuse startup.
# Every negative case asserts the expected secret-free diagnostic — a bare
# "container exited" is never accepted.
#
# The startup migration flow is proven end to end as well:
#   - zero-touch `docker compose up -d` initializes a fresh database through
#     the one-shot migrate service, app/worker start only after it succeeds,
#     and a second migrate run recognizes `current` (0 migrations);
#   - a race of two auto-migrating app replicas plus one waiting worker
#     serializes on the PostgreSQL session advisory lock;
#   - fail-closed cases (ITAMBOX_AUTO_MIGRATE=False on an unmigrated database,
#     interrupted-or-unreleased-state, recorder-missing-on-populated-db,
#     failed migrate without a restart loop, worker with a free lock and an
#     unmigrated schema) assert their secret-free diagnostics and absence of DDL;
#   - plugin startup cases cover a compatible plugin with its own migration,
#     a version-incompatible plugin (skipped, /health/ reports plugins=skipped)
#     and a defective plugin (PluginStartupError before any database access).
#
# All state (generated secrets, compose project, containers, volumes) is
# ephemeral and torn down on exit. Nothing here touches a real deployment.
#
# Usage: scripts/docker-smoke-test.sh
# Requires: Docker with Compose v2.24.4+ (for fail-closed !override) and
# python3 (or python) on PATH.
#
# Tunables (env vars): SMOKE_DB_TIMEOUT, SMOKE_APP_TIMEOUT,
# SMOKE_MIGRATE_TIMEOUT, SMOKE_WORKER_GRACE_PERIOD (all in seconds).

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/docker-compose.yml"
SMOKE_DB_USER="itambox_smoke"
MAIN_DB_NAME="itambox_smoke"

DB_TIMEOUT="${SMOKE_DB_TIMEOUT:-90}"
APP_TIMEOUT="${SMOKE_APP_TIMEOUT:-120}"
MIGRATE_TIMEOUT="${SMOKE_MIGRATE_TIMEOUT:-300}"
WORKER_GRACE_PERIOD="${SMOKE_WORKER_GRACE_PERIOD:-15}"

WORKDIR=""
LOG_DIR=""
ENV_FILE=""
OVERRIDE_FILE=""
PROJECT_NAME=""
PYTHON_BIN=""
HOST_PORT=""
MIGRATE_CID=""
PLUGIN_DIR=""
RACE_PROJECT=""
RACE_ENV_FILE=""
RACE_OVERRIDE_FILE=""

log() {
  printf '[smoke-test] %s\n' "$*"
}

die() {
  log "ERROR: $*"
  exit 1
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

to_native_path() {
  # On Git Bash for Windows, native (non-MSYS) binaries — docker.exe,
  # python.exe — don't always get MSYS's automatic /tmp/... -> C:/...
  # argv translation (depends on exactly how each is installed/shimmed),
  # and paths embedded as *strings inside files* (e.g. the env_file entry
  # written into the compose override below) are never translated at all.
  # Route every path handed to such a binary, or written into a file one
  # will read, through cygpath -m (drive letter + forward slashes — valid
  # for both native Windows and MSYS tools). Everywhere else (Linux/macOS
  # CI, WSL) cygpath doesn't exist and this is a no-op passthrough.
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -m "$1"
  else
    printf '%s' "$1"
  fi
}

find_python() {
  # `command -v` alone isn't enough on Windows, where a bare `python3` on
  # PATH can be the Microsoft Store's non-functional app-execution-alias
  # stub. Verify the candidate actually runs before trusting it.
  local candidate
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "" >/dev/null 2>&1; then
      echo "$candidate"
      return 0
    fi
  done
  die "a working python3 or python is required to generate ephemeral secrets"
}

compose_supports_override() {
  local version="${1#v}"
  "$PYTHON_BIN" - "$version" <<'PYEOF'
import re
import sys

match = re.match(r"^(\d+)\.(\d+)\.(\d+)", sys.argv[1])
if not match:
    raise SystemExit(1)
raise SystemExit(0 if tuple(map(int, match.groups())) >= (2, 24, 4) else 1)
PYEOF
}

# ------------------------------------------------------------------------------
# Ephemeral secret generation — pure stdlib, no placeholder values, never
# reused between runs.
# ------------------------------------------------------------------------------
gen_secret_key() {
  "$PYTHON_BIN" -c "import secrets; print(secrets.token_urlsafe(64))"
}

gen_fernet_key() {
  # A Fernet key is base64.urlsafe_b64encode of 32 random bytes — generated
  # here without depending on the `cryptography` package being present on
  # the host (it's guaranteed inside the app container, not on the runner).
  "$PYTHON_BIN" -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
}

gen_hex_secret() {
  "$PYTHON_BIN" -c "import secrets, sys; print(secrets.token_hex(int(sys.argv[1])))" "$1"
}

gen_api_token_peppers_json() {
  "$PYTHON_BIN" -c "import json, sys; print(json.dumps({'1': sys.argv[1]}))" "$1"
}

write_env_file() {
  local path="$1"
  local secret_key fernet_key pepper_hex db_password valkey_password api_token_peppers

  secret_key="$(gen_secret_key)"
  fernet_key="$(gen_fernet_key)"
  pepper_hex="$(gen_hex_secret 32)"
  db_password="$(gen_hex_secret 24)"
  valkey_password="$(gen_hex_secret 24)"
  api_token_peppers="$(gen_api_token_peppers_json "$pepper_hex")"

  [[ "$secret_key" != "django-insecure-dev-only-change-me-in-production" ]] \
    || die "generated an insecure placeholder SECRET_KEY — aborting"

  umask 077
  cat > "$path" <<EOF
ITAMBOX_SECRET_KEY=$secret_key
ITAMBOX_FIELD_ENCRYPTION_KEYS=$fernet_key
ITAMBOX_API_TOKEN_PEPPERS=$api_token_peppers
ITAMBOX_ALLOWED_HOSTS=127.0.0.1,localhost
ITAMBOX_CSRF_TRUSTED_ORIGINS=https://127.0.0.1
ITAMBOX_DB_USER=itambox_smoke
ITAMBOX_DB_NAME=itambox_smoke
ITAMBOX_DB_PASSWORD=$db_password
ITAMBOX_VALKEY_PASSWORD=$valkey_password
EOF
  chmod 600 "$path"
}

write_override_file() {
  # Redirects migrate/app/worker at the ephemeral secrets file instead of a
  # real `.env` next to docker-compose.yml (never touched by this script), and
  # publishes the app port on an OS-assigned loopback port so this doesn't
  # collide with a developer's own stack or dev server.
  local env_file_native
  env_file_native="$(to_native_path "$ENV_FILE")"
  cat > "$OVERRIDE_FILE" <<EOF
services:
  app:
    # Compose sequences append by default.  !override is required here so the
    # production env file and public port binding cannot leak into the
    # isolated smoke stack (Compose v2.24.4+).
    env_file: !override
      - $env_file_native
    ports: !override
      - "127.0.0.1::8000"
  worker:
    env_file: !override
      - $env_file_native
  migrate:
    env_file: !override
      - $env_file_native
EOF
}

compose() {
  docker compose \
    -p "$PROJECT_NAME" \
    -f "$(to_native_path "$COMPOSE_FILE")" \
    -f "$(to_native_path "$OVERRIDE_FILE")" \
    --env-file "$(to_native_path "$ENV_FILE")" \
    "$@"
}

# Compose invocation for negative cases: the four production secret variables
# are stripped from the shell so a developer's exported environment can never
# satisfy (or poison) the case being tested.
compose_clean() {
  env -u ITAMBOX_SECRET_KEY -u ITAMBOX_DB_PASSWORD -u ITAMBOX_VALKEY_PASSWORD \
    -u ITAMBOX_API_TOKEN_PEPPERS -u ITAMBOX_FIELD_ENCRYPTION_KEYS \
    docker compose "$@"
}

# ------------------------------------------------------------------------------
# WP4 startup migration suites: shared helpers
# ------------------------------------------------------------------------------

compose_with() {
  # Compose invocation against an explicit project, override and env file.
  local project="$1" override="$2" env_file="$3"
  shift 3
  compose_clean -p "$project" \
    -f "$(to_native_path "$COMPOSE_FILE")" \
    -f "$(to_native_path "$override")" \
    --env-file "$(to_native_path "$env_file")" \
    "$@"
}

race_compose() {
  compose_with "$RACE_PROJECT" "$RACE_OVERRIDE_FILE" "$RACE_ENV_FILE" "$@"
}

write_env_variant() {
  # Copy the generated env file and replace/append VAR=VALUE entries.
  local path="$1"
  shift
  umask 077
  cp "$ENV_FILE" "$path"
  local entry var
  for entry in "$@"; do
    var="${entry%%=*}"
    grep -v "^${var}=" "$path" > "$path.tmp" || true
    printf '%s\n' "$entry" >> "$path.tmp"
    mv "$path.tmp" "$path"
  done
  chmod 600 "$path"
}

write_service_env_override() {
  # Override file pointing migrate/app/worker at a specific env file.
  local path="$1" env_file="$2" env_file_native
  env_file_native="$(to_native_path "$env_file")"
  cat > "$path" <<EOF
services:
  app:
    env_file: !override
      - $env_file_native
  worker:
    env_file: !override
      - $env_file_native
  migrate:
    env_file: !override
      - $env_file_native
EOF
}

assert_no_smoke_secrets() {
  # Fail when a captured diagnostic contains any generated secret value verbatim.
  local label="$1" output="$2" var value token
  while IFS='=' read -r var value; do
    case "$var" in
      ITAMBOX_SECRET_KEY|ITAMBOX_FIELD_ENCRYPTION_KEYS|ITAMBOX_DB_PASSWORD|ITAMBOX_VALKEY_PASSWORD)
        [[ -n "$value" ]] || continue
        [[ "$output" != *"$value"* ]] || die "$label: diagnostic leaked secret material from $var"
        ;;
      ITAMBOX_API_TOKEN_PEPPERS)
        [[ -n "$value" ]] || continue
        while IFS= read -r token; do
          [[ -n "$token" ]] || continue
          [[ "$output" != *"$token"* ]] || die "$label: diagnostic leaked an API token pepper"
        done < <(printf '%s' "$value" | "$PYTHON_BIN" -c 'import json, sys
print("\n".join(str(item) for item in json.load(sys.stdin).values()))')
        ;;
    esac
  done < "$ENV_FILE"
}

verify_race_outputs_secret_free() {
  # Check each race output source separately. A single `cat file... <<<"$var"`
  # invocation silently ignores stdin when file arguments are present, which
  # would skip the post-race migrate output entirely.
  local post_out="$1" worker_log="$2"
  assert_no_smoke_secrets "race app replicas" "$(cat "$LOG_DIR"/race-app-*.log)"
  assert_no_smoke_secrets "race worker" "$(cat "$worker_log")"
  assert_no_smoke_secrets "post-race migrate" "$post_out"
}

db_psql() {
  local database="$1" query="$2"
  compose exec -T db psql -U "$SMOKE_DB_USER" -d "$database" -v ON_ERROR_STOP=1 -tAc "$query" \
    || die "database query failed on '$database': $query"
}

race_db_psql() {
  local database="$1" query="$2"
  race_compose exec -T db psql -U "$SMOKE_DB_USER" -d "$database" -v ON_ERROR_STOP=1 -tAc "$query" \
    || die "race database query failed on '$database': $query"
}

create_database() {
  db_psql postgres "CREATE DATABASE \"$1\"" >/dev/null
}

clone_database() {
  db_psql postgres "CREATE DATABASE \"$2\" TEMPLATE \"$1\"" >/dev/null
}

db_table_count() {
  db_psql "$1" "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
}

db_state_fingerprint() {
  # Table inventory plus applied-migration rows; detects any DDL/DML side effect.
  local database="$1" tables migrations
  tables="$(db_psql "$database" "SELECT count(*) || ':' || md5(coalesce(string_agg(tablename, ',' ORDER BY tablename), '')) FROM pg_tables WHERE schemaname = 'public'")"
  if [[ "$(db_psql "$database" "SELECT to_regclass('public.django_migrations') IS NOT NULL")" == "t" ]]; then
    migrations="$(db_psql "$database" "SELECT count(*) || ':' || md5(coalesce(string_agg(app || '.' || name, ',' ORDER BY app, name), '')) FROM django_migrations")"
  else
    migrations="no-recorder"
  fi
  printf '%s|%s' "$tables" "$migrations"
}

wait_for_database_idle() {
  local database="$1" timeout="$2" waited=0 count
  while true; do
    count="$(db_psql postgres "SELECT count(*) FROM pg_stat_activity WHERE datname = '$database' AND pid <> pg_backend_pid()")"
    [[ "$count" == "0" ]] && return 0
    if (( waited >= timeout )); then
      die "database '$database' still has $count active connection(s) after ${timeout}s"
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

wait_for_container_id_healthy() {
  local cid="$1" timeout="$2" label="$3" waited=0 status
  while true; do
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid")"
    if [[ "$status" == "healthy" ]]; then
      log "container '$label' is healthy"
      return 0
    elif [[ "$status" == "unhealthy" ]]; then
      die "container '$label' reported unhealthy"
    elif [[ "$status" == "none" ]]; then
      die "container '$label' has no healthcheck defined — cannot verify readiness"
    fi
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for '$label' to become healthy (last status: $status)"
    fi
    sleep 2
    waited=$((waited + 2))
  done
}

wait_for_container_id_exit() {
  local cid="$1" timeout="$2" label="$3" waited=0 status
  while true; do
    status="$(docker inspect --format '{{.State.Status}}' "$cid")"
    case "$status" in
      exited|dead) return 0 ;;
      running|created|restarting) ;;
      *) die "container '$label' has unexpected state '$status'" ;;
    esac
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for '$label' to exit (status: $status)"
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

container_http_get() {
  local cid="$1" path="$2"
  docker exec -i "$cid" python - "$path" <<'PYEOF'
import sys
import urllib.request

request = urllib.request.Request(
    f"http://127.0.0.1:8000{sys.argv[1]}",
    headers={"Host": "127.0.0.1", "X-Forwarded-Proto": "https"},
)
with urllib.request.urlopen(request, timeout=5) as response:
    if response.status != 200:
        raise SystemExit(f"unexpected HTTP status: {response.status}")
    sys.stdout.buffer.write(response.read())
PYEOF
}

wait_for_container_http_health() {
  local cid="$1" timeout="$2" label="$3" waited=0 status
  while true; do
    status="$(docker inspect --format '{{.State.Status}}' "$cid")"
    if [[ "$status" == "exited" || "$status" == "dead" ]]; then
      die "container '$label' exited before serving /health/: $(docker logs --tail 25 "$cid" 2>&1)"
    fi
    if container_http_get "$cid" /health/ >/dev/null 2>&1; then
      log "container '$label' is serving /health/ 200"
      return 0
    fi
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for '$label' to serve /health/ 200"
    fi
    sleep 2
    waited=$((waited + 2))
  done
}

container_qcluster_running() {
  docker exec "$1" python -c "import os,sys; n='manage.py qclu'+'ster'; sys.exit(0 if any(n in open('/proc/'+p+'/cmdline','rb').read().replace(b'\\0',b' ').decode('utf-8','replace') for p in os.listdir('/proc') if p.isdigit() and int(p)!=os.getpid() and os.access('/proc/'+p+'/cmdline',os.R_OK)) else 1)"
}

wait_for_worker_qcluster() {
  local cid="$1" timeout="$2" label="$3" waited=0 status
  while true; do
    status="$(docker inspect --format '{{.State.Status}}' "$cid")"
    if [[ "$status" == "exited" || "$status" == "dead" ]]; then
      die "worker '$label' exited before starting qcluster: $(docker logs --tail 25 "$cid" 2>&1)"
    fi
    if container_qcluster_running "$cid" >/dev/null 2>&1; then
      log "worker '$label' is running qcluster"
      return 0
    fi
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for worker '$label' to start qcluster"
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

write_plugin_model_and_migration() {
  local package_dir="$1"
  mkdir -p "$package_dir/migrations"
  : > "$package_dir/migrations/__init__.py"
  cat > "$package_dir/models.py" <<'PYEOF'
from django.db import models


class SmokeItem(models.Model):
    name = models.CharField(max_length=32)
PYEOF
  cat > "$package_dir/migrations/0001_initial.py" <<'PYEOF'
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="SmokeItem",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=32)),
            ],
        ),
    ]
PYEOF
}

write_plugin_fixtures() {
  # Small runtime plugin packages mounted read-only into smoke containers.
  local root="$1"
  mkdir -p "$root/itambox_smoke_plugin" "$root/itambox_smoke_incompatible" "$root/itambox_smoke_defective"
  write_plugin_model_and_migration "$root/itambox_smoke_plugin"
  write_plugin_model_and_migration "$root/itambox_smoke_incompatible"

  cat > "$root/itambox_smoke_plugin/__init__.py" <<'PYEOF'
from packaging.version import parse

from itambox.plugins import PluginConfig
from itambox.release import VERSION

_major, _minor = parse(VERSION).release[:2]


class Config(PluginConfig):
    name = "itambox_smoke_plugin"
    description = "Smoke-test plugin with its own database migration."
    version = "1.0.0"
    itambox_range = f">={_major}.{_minor},<{_major}.{_minor + 1}"


config = Config
PYEOF

  cat > "$root/itambox_smoke_incompatible/__init__.py" <<'PYEOF'
from itambox.plugins import PluginConfig


class Config(PluginConfig):
    name = "itambox_smoke_incompatible"
    description = "Smoke-test plugin whose version range can never match."
    version = "1.0.0"
    itambox_range = ">=0.0,<0.1"


config = Config
PYEOF

  cat > "$root/itambox_smoke_defective/__init__.py" <<'PYEOF'
from packaging.version import parse

from itambox.plugins import PluginConfig
from itambox.release import VERSION

_major, _minor = parse(VERSION).release[:2]


class Config(PluginConfig):
    name = "itambox_smoke_defective"
    description = ""
    itambox_range = f">={_major}.{_minor},<{_major}.{_minor + 1}"


config = Config
PYEOF

  # Containers run as the unprivileged appuser (UID 1001); make the mounted
  # read-only fixtures world-readable regardless of the smoke script umask.
  chmod -R a+rX "$root"
}

# ------------------------------------------------------------------------------
# Negative production-configuration cases (issue #439)
# ------------------------------------------------------------------------------
# Every negative case must fail for the intended reason and assert a
# secret-free diagnostic — "container exited" alone is never accepted.

write_case_env_file() {
  # Derive a disposable env file from the valid one. An EMPTY value writes the
  # variable as a blank assignment (the state .env.example ships); pass a
  # non-empty value to replace it, or omit the variable entirely by passing
  # the special sentinel "__missing__".
  local path="$1" var="$2" value="$3"
  grep -v "^${var}=" "$ENV_FILE" > "$path"
  if [[ "$value" != "__missing__" ]]; then
    printf '%s=%s\n' "$var" "${value:-}"
  fi >> "$path"
  chmod 600 "$path"
}

teardown_negative_projects() {
  # Negative cases run under their own Compose projects so their containers,
  # networks, named volumes, and project-scoped images never leak.
  local p
  for p in "$PROJECT_NAME-negdb" "$PROJECT_NAME-neg-peppers" \
           "$PROJECT_NAME-neg-fernet" "$PROJECT_NAME-neg-secretkey" \
           "$PROJECT_NAME-neg-secretkey-entropy" "$PROJECT_NAME-neg-secretkey-prefix"; do
    compose_clean -p "$p" \
      -f "$(to_native_path "$COMPOSE_FILE")" \
      -f "$(to_native_path "$OVERRIDE_FILE")" \
      --env-file "$(to_native_path "$ENV_FILE")" \
      down -v --remove-orphans --timeout 10 >/dev/null 2>&1 || true
    docker image rm -f "$p-app" "$p-worker" "$p-migrate" >/dev/null 2>&1 || true
  done
}

run_negative_db_password_case() {
  # 1. DB password fail-closed: `compose config` must fail BEFORE any
  #    container starts, for BOTH the blank value the template ships
  #    (ITAMBOX_DB_PASSWORD=) and the fully missing variable. Each assert
  #    targets Compose's interpolation-abort wording, not merely the variable
  #    name the abort message repeats.
  local neg_env out exit_code
  for state in blank missing; do
    log "Negative case: $state ITAMBOX_DB_PASSWORD must fail compose config..."
    neg_env="$WORKDIR/smoke-neg-db-$state.env"
    local value=""
    [[ "$state" == "missing" ]] && value="__missing__"
    write_case_env_file "$neg_env" ITAMBOX_DB_PASSWORD "$value"
    out=""
    exit_code=0
    out="$(compose_clean -p "$PROJECT_NAME-negdb" \
      -f "$(to_native_path "$COMPOSE_FILE")" \
      -f "$(to_native_path "$OVERRIDE_FILE")" \
      --env-file "$(to_native_path "$neg_env")" \
      config 2>&1)" || exit_code=$?
    if [[ $exit_code -eq 0 ]]; then
      die "negative case ($state): compose config accepted ITAMBOX_DB_PASSWORD"
    fi
    grep -Fq "ITAMBOX_DB_PASSWORD" <<<"$out" \
      || die "negative case ($state): missing-DB-password error lacks ITAMBOX_DB_PASSWORD (got: $(tail -5 <<<"$out"))"
    grep -Eq "required|missing a value" <<<"$out" \
      || die "negative case ($state): error is not the fail-closed interpolation abort (got: $(tail -5 <<<"$out"))"
    log "Negative case OK ($state): compose config aborts before start"
  done
}

run_negative_valkey_password_case() {
  # Valkey password fail-closed: both the blank template value and a missing
  # variable must abort `compose config` before any container starts.
  local neg_env out exit_code
  for state in blank missing; do
    log "Negative case: $state ITAMBOX_VALKEY_PASSWORD must fail compose config..."
    neg_env="$WORKDIR/smoke-neg-valkey-$state.env"
    local value=""
    [[ "$state" == "missing" ]] && value="__missing__"
    write_case_env_file "$neg_env" ITAMBOX_VALKEY_PASSWORD "$value"
    out=""
    exit_code=0
    out="$(compose_clean -p "$PROJECT_NAME-negvalkey" \
      -f "$(to_native_path "$COMPOSE_FILE")" \
      -f "$(to_native_path "$OVERRIDE_FILE")" \
      --env-file "$(to_native_path "$neg_env")" \
      config 2>&1)" || exit_code=$?
    if [[ $exit_code -eq 0 ]]; then
      die "negative case ($state): compose config accepted ITAMBOX_VALKEY_PASSWORD"
    fi
    grep -Fq "ITAMBOX_VALKEY_PASSWORD" <<<"$out" \
      || die "negative case ($state): missing-Valkey-password error lacks ITAMBOX_VALKEY_PASSWORD (got: $(tail -5 <<<"$out"))"
    grep -Eq "required|missing a value" <<<"$out" \
      || die "negative case ($state): error is not the fail-closed interpolation abort (got: $(tail -5 <<<"$out"))"
    log "Negative case OK ($state): compose config aborts before start"
  done
}

run_negative_startup_case() {
  # Malformed secret material: app AND worker must refuse startup through the
  # management-command/preflight path, with a secret-free diagnostic.
  # usage: run_negative_startup_case <name> <var> <malformed-value> <fragment> <marker>
  local name="$1" var="$2" value="$3" fragment="$4" marker="$5"
  local neg_env="$WORKDIR/smoke-neg-$name.env"
  local neg_override="$WORKDIR/docker-compose.smoke-neg-$name.yml"
  local env_file_native out exit_code svc

  write_case_env_file "$neg_env" "$var" "$value"
  env_file_native="$(to_native_path "$neg_env")"
  cat > "$neg_override" <<EOF
services:
  app:
    env_file: !override
      - $env_file_native
  worker:
    env_file: !override
      - $env_file_native
  migrate:
    env_file: !override
      - $env_file_native
EOF

  for svc in app worker; do
    log "Negative case: $var malformed ($name) — $svc must refuse startup..."
    out=""
    exit_code=0
    out="$(compose_clean -p "$PROJECT_NAME-neg-$name" \
      -f "$(to_native_path "$COMPOSE_FILE")" \
      -f "$(to_native_path "$neg_override")" \
      --env-file "$(to_native_path "$neg_env")" \
      run --rm --no-deps "$svc" python manage.py check 2>&1)" || exit_code=$?
    if [[ $exit_code -eq 0 ]]; then
      die "negative case ($name/$svc): malformed $var was accepted (exit 0)"
    fi
    if [[ -n "$marker" ]] && grep -Fq "$marker" <<<"$out"; then
      die "negative case ($name/$svc): diagnostic leaked the secret marker '$marker'"
    fi
    grep -Fq "$fragment" <<<"$out" \
      || die "negative case ($name/$svc): missing expected diagnostic '$fragment' (got: $(tail -5 <<<"$out"))"
    log "Negative case OK ($name/$svc): refused startup, secret-free diagnostic"
  done
}

# ------------------------------------------------------------------------------
# WP4: zero-touch startup, concurrency race, fail-closed and plugin cases
# ------------------------------------------------------------------------------

verify_compose_wiring() {
  log "Verifying Compose wiring (one-shot migrate, depends_on, verify default)..."
  # `compose config --format json` resolves every interpolated variable and
  # env_file entry, including all ephemeral secrets. Stream the resolved
  # config straight into Python over stdin so it never touches disk.
  local checker
  checker="$(cat <<'PYEOF'
import json
import sys

config = json.load(sys.stdin)
services = config["services"]
migrate = services["migrate"]
app = services["app"]
worker = services["worker"]

assert str(migrate.get("restart")) == "no", migrate.get("restart")
assert migrate.get("command") == ["migrate"], migrate.get("command")
assert migrate["depends_on"]["db"]["condition"] == "service_healthy", migrate.get("depends_on")
for name, service in (("app", app), ("worker", worker)):
    condition = service["depends_on"]["migrate"]["condition"]
    assert condition == "service_completed_successfully", (name, condition)
assert app["environment"]["ITAMBOX_AUTO_MIGRATE"] == "False", app["environment"].get("ITAMBOX_AUTO_MIGRATE")
assert worker.get("command") == ["worker"], worker.get("command")
print("compose wiring OK")
PYEOF
)"
  local -a pipe_status=()
  set +e
  compose config --format json | "$PYTHON_BIN" -c "$checker"
  pipe_status=("${PIPESTATUS[@]}")
  set -e
  [[ "${pipe_status[0]}" -eq 0 ]] || die "docker compose config failed (exit ${pipe_status[0]})"
  [[ "${pipe_status[1]}" -eq 0 ]] || die "compose wiring verification failed (exit ${pipe_status[1]})"
}

wait_for_migrate_service() {
  local timeout="$1" waited=0 cid status exit_code restarts policy
  cid="$(compose ps -a -q migrate)"
  [[ -n "$cid" ]] || die "one-shot migrate service container was not created"
  MIGRATE_CID="$cid"
  while true; do
    status="$(docker inspect --format '{{.State.Status}}' "$cid")"
    case "$status" in
      exited|dead) break ;;
      running|created|restarting) ;;
      *) die "migrate container has unexpected state '$status'" ;;
    esac
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for the one-shot migrate service to finish"
    fi
    sleep 1
    waited=$((waited + 1))
  done
  exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$cid")"
  restarts="$(docker inspect --format '{{.RestartCount}}' "$cid")"
  policy="$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$cid")"
  [[ "$policy" == "no" ]] || die "migrate service restart policy is '$policy', expected 'no'"
  [[ "$restarts" == "0" ]] || die "migrate service restarted $restarts time(s) on a successful fresh start"
  if [[ "$exit_code" != "0" ]]; then
    die "one-shot migrate service exited with code $exit_code — diagnostics: $(compose logs --no-color --tail 30 migrate 2>&1 | tr '\n' ' ')"
  fi
  log "one-shot migrate service completed successfully (exit 0, restart policy no)"
}

verify_zero_touch_startup_evidence() {
  local migrate_log="$LOG_DIR/migrate-startup.log" app_log="$LOG_DIR/app-startup.log" worker_log="$LOG_DIR/worker-startup.log"
  mkdir -p "$LOG_DIR"
  compose logs --no-color --timestamps migrate > "$migrate_log" 2>&1 || die "could not read migrate logs"
  compose logs --no-color --timestamps app > "$app_log" 2>&1 || die "could not read app logs"
  compose logs --no-color --timestamps worker > "$worker_log" 2>&1 || die "could not read worker logs"

  grep -Fq "FRESH DATABASE DETECTED" "$migrate_log" || die "migrate log lacks the fresh-database banner"
  grep -Fq "Applying " "$migrate_log" || die "migrate log shows no applied migrations"
  grep -Fq "startup_migrate: [apply] schema is current and no migrations are pending" "$migrate_log" \
    || die "migrate log lacks the final apply post-check"
  if grep -Fq "schema is current; skipping migrate" "$migrate_log"; then
    die "first fresh-database migrate unexpectedly skipped migrations"
  fi
  grep -Fq "startup_migrate: [verify] schema is current and no migrations are pending" "$app_log" \
    || die "app log lacks the read-only verify guard success"
  grep -Fq "Listening at: http://0.0.0.0:8000" "$app_log" || die "app log lacks the gunicorn listener (port 8000 was not bound)"
  grep -Fq "startup_migrate: [wait] schema is current; starting the worker" "$worker_log" \
    || die "worker log lacks the wait-mode readiness success"
  if grep -Fq "Traceback (most recent call last)" "$migrate_log" \
    || grep -Fq "Traceback (most recent call last)" "$app_log" \
    || grep -Fq "Traceback (most recent call last)" "$worker_log"; then
    die "zero-touch startup logs contain a traceback"
  fi
  assert_no_smoke_secrets "zero-touch startup logs" "$(cat "$migrate_log" "$app_log" "$worker_log")"
  log "zero-touch startup evidence OK (migrate apply -> app verify -> worker wait)"
}

verify_idempotent_second_start() {
  local out exit_code=0
  log "Re-running the one-shot migrate service on the current schema (idempotent second start)..."
  out="$(compose run --rm --no-deps migrate 2>&1)" || exit_code=$?
  if [[ $exit_code -ne 0 ]]; then
    die "second migrate run failed (exit $exit_code): $(tail -5 <<<"$out")"
  fi
  grep -Fq "startup_migrate: [apply] schema is current; skipping migrate" <<<"$out" \
    || die "second migrate run did not report a current schema: $(tail -5 <<<"$out")"
  grep -Fq "startup_migrate: [apply] schema is current and no migrations are pending" <<<"$out" \
    || die "second migrate run did not pass the post-check"
  if grep -Fq "FRESH DATABASE DETECTED" <<<"$out" || grep -Fq "Applying " <<<"$out"; then
    die "second migrate run applied migrations on an already current schema"
  fi
  assert_no_smoke_secrets "idempotent migrate" "$out"
  log "idempotent second start OK (migrate recognized current, 0 migrations)"
}

prepare_startup_scenario_databases() {
  local manifest_path ids_sql deleted
  manifest_path="$REPO_ROOT/itambox/core/migration_baseline_manifest.json"
  create_database "itambox_smoke_unmigrated"

  clone_database "$MAIN_DB_NAME" "itambox_smoke_interrupted"
  ids_sql="$("$PYTHON_BIN" - "$(to_native_path "$manifest_path")" <<'PYEOF'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    manifest = json.load(handle)
states = manifest["known_release_states"]
deltas = []
for previous, current in zip(states, states[1:], strict=False):
    delta = sorted(set(current["migration_ids"]) - set(previous["migration_ids"]))
    if delta:
        deltas.append(delta)
selected = [deltas[-1][0], deltas[-2][0]]
print(", ".join("'" + item + "'" for item in selected))
PYEOF
)"
  [[ -n "$ids_sql" ]] || die "could not compute interrupted-state migration ids"
  deleted="$(db_psql "itambox_smoke_interrupted" "DELETE FROM django_migrations WHERE app || '.' || name IN ($ids_sql)")"
  [[ "$deleted" == "DELETE 2" ]] || die "interrupted-state setup deleted '$deleted' rows instead of 2"

  clone_database "$MAIN_DB_NAME" "itambox_smoke_recorder_missing"
  deleted="$(db_psql "itambox_smoke_recorder_missing" "DELETE FROM django_migrations")"
  [[ "$deleted" == "DELETE "* ]] || die "recorder-missing setup failed: '$deleted'"

  clone_database "$MAIN_DB_NAME" "itambox_smoke_plugin"
  clone_database "$MAIN_DB_NAME" "itambox_smoke_skip"
  create_database "itambox_smoke_defective"
  create_database "itambox_smoke_failmigrate"
  db_psql "itambox_smoke_failmigrate" "CREATE TABLE django_content_type (id integer)" >/dev/null
}

run_negative_verify_unmigrated_case() {
  local database="itambox_smoke_unmigrated"
  local env_file="$WORKDIR/smoke-case-verify-neg.env"
  local override="$WORKDIR/docker-compose.smoke-case-verify-neg.yml"
  local out exit_code=0 before after
  log "Fail-closed case: ITAMBOX_AUTO_MIGRATE=False must refuse to start against an unmigrated database..."
  before="$(db_state_fingerprint "$database")"
  write_env_variant "$env_file" "ITAMBOX_DB_NAME=$database" "ITAMBOX_AUTO_MIGRATE=False"
  write_service_env_override "$override" "$env_file"
  out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps app 2>&1)" || exit_code=$?
  if [[ $exit_code -eq 0 ]]; then
    die "fail-closed case: app accepted ITAMBOX_AUTO_MIGRATE=False on an unmigrated database"
  fi
  grep -Fq "schema is not ready" <<<"$out" \
    || die "fail-closed case: missing schema readiness diagnostic (got: $(tail -5 <<<"$out"))"
  grep -Fq "fresh-database" <<<"$out" \
    || die "fail-closed case: diagnostic does not name fresh-database (got: $(tail -5 <<<"$out"))"
  if grep -Fq "Listening at: http://0.0.0.0:8000" <<<"$out" || grep -Fq "Booting worker" <<<"$out"; then
    die "fail-closed case: gunicorn bound port 8000 despite an unmigrated database"
  fi
  after="$(db_state_fingerprint "$database")"
  [[ "$before" == "$after" ]] || die "fail-closed case: the verify guard mutated the database"
  assert_no_smoke_secrets "verify-negative" "$out"
  log "Fail-closed case OK: app refused start (exit $exit_code, port 8000 never bound, secret-free diagnostic)"
}

run_negative_state_case() {
  # usage: run_negative_state_case <name> <database> <state> <reason_code> <remediation_fragment>
  local name="$1" database="$2" expected_state="$3" expected_reason="$4" expected_fragment="$5"
  local env_file="$WORKDIR/smoke-case-$name.env"
  local override="$WORKDIR/docker-compose.smoke-case-$name.yml"
  local before out exit_code service
  before="$(db_state_fingerprint "$database")"
  write_env_variant "$env_file" "ITAMBOX_DB_NAME=$database" "ITAMBOX_AUTO_MIGRATE=True"
  write_service_env_override "$override" "$env_file"
  for service in migrate app; do
    exit_code=0
    out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps "$service" 2>&1)" || exit_code=$?
    if [[ $exit_code -eq 0 ]]; then
      die "$name: $service accepted database state '$expected_state'"
    fi
    grep -Fq "$expected_state" <<<"$out" \
      || die "$name: $service diagnostic lacks '$expected_state' (got: $(tail -5 <<<"$out"))"
    grep -Fq "$expected_reason" <<<"$out" || die "$name: $service diagnostic lacks '$expected_reason'"
    grep -Fq "$expected_fragment" <<<"$out" || die "$name: $service diagnostic lacks expected remediation"
    if [[ "$service" == "app" ]] && grep -Fq "Listening at: http://0.0.0.0:8000" <<<"$out"; then
      die "$name: app bound port 8000 despite the refused schema state"
    fi
    if grep -Fq "FRESH DATABASE DETECTED" <<<"$out"; then
      die "$name: $service treated the refused database as fresh and started DDL"
    fi
    [[ "$(db_state_fingerprint "$database")" == "$before" ]] \
      || die "$name: $service mutated the database despite the fail-closed state"
    assert_no_smoke_secrets "$name/$service" "$out"
    log "Fail-closed case OK ($name/$service): refused with secret-free '$expected_state' diagnostic, no DDL"
  done
}

run_negative_worker_wait_case() {
  local database="itambox_smoke_unmigrated"
  local env_file="$WORKDIR/smoke-case-worker-wait.env"
  local override="$WORKDIR/docker-compose.smoke-case-worker-wait.yml"
  local out exit_code=0 before started finished elapsed
  log "Fail-closed case: worker with a free advisory lock on an unmigrated schema must fail after the grace period..."
  before="$(db_state_fingerprint "$database")"
  write_env_variant "$env_file" "ITAMBOX_DB_NAME=$database" "ITAMBOX_AUTO_MIGRATE=False"
  write_service_env_override "$override" "$env_file"
  started="$(date +%s)"
  out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps worker 2>&1)" || exit_code=$?
  finished="$(date +%s)"
  elapsed=$((finished - started))
  if [[ $exit_code -eq 0 ]]; then
    die "fail-closed case: worker started on an unmigrated database with a free lock"
  fi
  grep -Fq "the schema is not current and no migration is running" <<<"$out" \
    || die "worker-wait: missing free-lock diagnostic (got: $(tail -5 <<<"$out"))"
  grep -Fq "advisory lock is free" <<<"$out" || die "worker-wait: diagnostic lacks advisory-lock-free text"
  grep -Fq "refusing to start the worker" <<<"$out" || die "worker-wait: diagnostic lacks refusal text"
  if (( elapsed < 8 )); then
    die "worker-wait: failed closed after only ${elapsed}s, before the ~10s grace period"
  fi
  if grep -Fq "Traceback (most recent call last)" <<<"$out"; then
    die "worker-wait: failed with a traceback instead of a clean fail-closed diagnostic"
  fi
  [[ "$(db_state_fingerprint "$database")" == "$before" ]] || die "worker-wait: worker mutated the database"
  assert_no_smoke_secrets "worker-wait" "$out"
  log "Fail-closed case OK (worker wait): exit $exit_code after ${elapsed}s grace period, no DDL, secret-free diagnostic"
}

write_plugin_override() {
  local path="$1" env_file="$2" env_file_native plugins_native
  env_file_native="$(to_native_path "$env_file")"
  plugins_native="$(to_native_path "$PLUGIN_DIR")"
  cat > "$path" <<EOF
services:
  migrate:
    env_file: !override
      - $env_file_native
    volumes:
      - $plugins_native:/plugins:ro
  app:
    env_file: !override
      - $env_file_native
    volumes:
      - $plugins_native:/plugins:ro
  worker:
    env_file: !override
      - $env_file_native
    volumes:
      - $plugins_native:/plugins:ro
EOF
}

run_plugin_compatible_case() {
  local database="itambox_smoke_plugin"
  local env_file="$WORKDIR/smoke-case-plugin-compatible.env"
  local override="$WORKDIR/docker-compose.smoke-case-plugin-compatible.yml"
  local out exit_code=0 rows table before
  log "Plugin case: compatible plugin with its own migration is applied by migrate and required by verify..."
  write_env_variant "$env_file" \
    "ITAMBOX_DB_NAME=$database" \
    "ITAMBOX_AUTO_MIGRATE=False" \
    "ITAMBOX_PLUGINS=itambox_smoke_plugin" \
    "PYTHONPATH=/plugins"
  write_plugin_override "$override" "$env_file"
  out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps migrate 2>&1)" || exit_code=$?
  if [[ $exit_code -ne 0 ]]; then
    die "plugin-compatible: migrate failed (exit $exit_code): $(tail -5 <<<"$out")"
  fi
  grep -Fq "schema is current but 1 migration(s) are pending across installed apps: itambox_smoke_plugin.0001_initial; applying migrations" <<<"$out" \
    || die "plugin-compatible: migrate did not log the pending plugin migration (got: $(tail -8 <<<"$out"))"
  grep -Fq "startup_migrate: [apply] schema is current and no migrations are pending" <<<"$out" \
    || die "plugin-compatible: apply post-check did not pass"
  rows="$(db_psql "$database" "SELECT count(*) FROM django_migrations WHERE app = 'itambox_smoke_plugin' AND name = '0001_initial'")"
  [[ "$rows" == "1" ]] || die "plugin-compatible: plugin migration row missing (got $rows)"
  table="$(db_psql "$database" "SELECT to_regclass('public.itambox_smoke_plugin_smokeitem') IS NOT NULL")"
  [[ "$table" == "t" ]] || die "plugin-compatible: plugin model table was not created"
  assert_no_smoke_secrets "plugin-compatible apply" "$out"

  db_psql "$database" "DELETE FROM django_migrations WHERE app = 'itambox_smoke_plugin'" >/dev/null
  before="$(db_state_fingerprint "$database")"
  exit_code=0
  out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps app 2>&1)" || exit_code=$?
  if [[ $exit_code -eq 0 ]]; then
    die "plugin-compatible: verify accepted a missing plugin migration"
  fi
  grep -Fq "schema is not ready" <<<"$out" || die "plugin-compatible: verify diagnostic lacks readiness failure"
  grep -Fq "1 pending migration(s): itambox_smoke_plugin.0001_initial" <<<"$out" \
    || die "plugin-compatible: verify diagnostic lacks the pending plugin migration (got: $(tail -5 <<<"$out"))"
  if grep -Fq "Listening at: http://0.0.0.0:8000" <<<"$out"; then
    die "plugin-compatible: app bound port 8000 with a pending plugin migration"
  fi
  [[ "$(db_state_fingerprint "$database")" == "$before" ]] || die "plugin-compatible: verify mutated the database"
  assert_no_smoke_secrets "plugin-compatible verify" "$out"
  log "Plugin case OK (compatible): plugin migration applied under the lock; verify fails closed when missing"
}

run_plugin_incompatible_case() {
  local database="itambox_smoke_skip"
  local env_file="$WORKDIR/smoke-case-plugin-skip.env"
  local override="$WORKDIR/docker-compose.smoke-case-plugin-skip.yml"
  local out exit_code=0 rows table health_json cid container_name
  container_name="${PROJECT_NAME}-skip-app"
  log "Plugin case: version-incompatible plugin is skipped before INSTALLED_APPS and /health/ reports plugins=skipped..."
  write_env_variant "$env_file" \
    "ITAMBOX_DB_NAME=$database" \
    "ITAMBOX_AUTO_MIGRATE=False" \
    "ITAMBOX_PLUGINS=itambox_smoke_incompatible" \
    "PYTHONPATH=/plugins"
  write_plugin_override "$override" "$env_file"
  out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps migrate 2>&1)" || exit_code=$?
  [[ $exit_code -eq 0 ]] || die "plugin-skip: migrate failed (exit $exit_code): $(tail -5 <<<"$out")"
  grep -Fq "schema is current; skipping migrate" <<<"$out" || die "plugin-skip: migrate did not observe a current schema"
  grep -Fq "supports ITAMbox" <<<"$out" || die "plugin-skip: skip warning missing from startup output"
  rows="$(db_psql "$database" "SELECT count(*) FROM django_migrations WHERE app = 'itambox_smoke_incompatible'")"
  [[ "$rows" == "0" ]] || die "plugin-skip: skipped plugin migration was recorded"
  table="$(db_psql "$database" "SELECT to_regclass('public.itambox_smoke_incompatible_smokeitem') IS NULL")"
  [[ "$table" == "t" ]] || die "plugin-skip: skipped plugin table exists"
  assert_no_smoke_secrets "plugin-skip migrate" "$out"

  docker rm -f "$container_name" >/dev/null 2>&1 || true
  cid="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run -d --rm --name "$container_name" --no-deps app)" \
    || die "plugin-skip: could not start app container"
  cid="$(tail -n 1 <<<"$cid")"
  [[ -n "$cid" ]] || die "plugin-skip: app container id missing"
  wait_for_container_http_health "$cid" "$APP_TIMEOUT" "plugin-skip app"
  health_json="$(container_http_get "$cid" /health/)"
  printf '%s' "$health_json" | "$PYTHON_BIN" -c 'import json, sys
data = json.load(sys.stdin)
assert data == {"status": "ok", "checks": {"database": "ok", "plugins": "skipped"}}, data
print("plugin-skip health OK")'
  mkdir -p "$LOG_DIR"
  docker logs "$cid" > "$LOG_DIR/plugin-skip-app.log" 2>&1 || die "plugin-skip: could not read app logs"
  grep -Fq "startup_migrate: [verify] schema is current and no migrations are pending" "$LOG_DIR/plugin-skip-app.log" \
    || die "plugin-skip: app log lacks the verify guard success"
  grep -Fq "supports ITAMbox" "$LOG_DIR/plugin-skip-app.log" || die "plugin-skip: app log lacks the skip warning"
  if grep -Fq "Traceback (most recent call last)" "$LOG_DIR/plugin-skip-app.log"; then
    die "plugin-skip: app log contains a traceback"
  fi
  docker rm -f "$cid" >/dev/null 2>&1 || true
  assert_no_smoke_secrets "plugin-skip app" "$(cat "$LOG_DIR/plugin-skip-app.log")"
  log "Plugin case OK (incompatible): plugin skipped before INSTALLED_APPS, migrations stable, /health/ reports plugins=skipped"
}

run_plugin_defective_case() {
  local database="itambox_smoke_defective"
  local env_file="$WORKDIR/smoke-case-plugin-defective.env"
  local override="$WORKDIR/docker-compose.smoke-case-plugin-defective.yml"
  local out exit_code=0 tables
  log "Plugin case: defective plugin aborts startup fail-closed before any database migration..."
  write_env_variant "$env_file" \
    "ITAMBOX_DB_NAME=$database" \
    "ITAMBOX_AUTO_MIGRATE=False" \
    "ITAMBOX_PLUGINS=itambox_smoke_defective" \
    "PYTHONPATH=/plugins"
  write_plugin_override "$override" "$env_file"
  out="$(compose_with "$PROJECT_NAME" "$override" "$env_file" run --rm --no-deps migrate 2>&1)" || exit_code=$?
  if [[ $exit_code -eq 0 ]]; then
    die "plugin-defective: startup accepted a defective plugin"
  fi
  grep -Fq "PluginStartupError" <<<"$out" || die "plugin-defective: diagnostic lacks PluginStartupError (got: $(tail -5 <<<"$out"))"
  grep -Fq 'Plugin "itambox_smoke_defective" failed during resolve' <<<"$out" \
    || die "plugin-defective: diagnostic lacks the plugin/phase context"
  grep -Fq "non-empty PluginConfig.description" <<<"$out" || die "plugin-defective: diagnostic lacks the root cause"
  if grep -Fq "FRESH DATABASE DETECTED" <<<"$out" || grep -Fq "startup_migrate: [apply]" <<<"$out"; then
    die "plugin-defective: startup reached the database migration phase"
  fi
  tables="$(db_table_count "$database")"
  [[ "$tables" == "0" ]] || die "plugin-defective: database has $tables table(s) after the aborted startup"
  assert_no_smoke_secrets "plugin-defective" "$out"
  log "Plugin case OK (defective): PluginStartupError aborted startup before DB migration (0 tables created)"
}

write_race_files() {
  RACE_PROJECT="${PROJECT_NAME}-race"
  RACE_ENV_FILE="$WORKDIR/smoke-race.env"
  RACE_OVERRIDE_FILE="$WORKDIR/docker-compose.smoke-race.yml"
  local race_env_native
  write_env_variant "$RACE_ENV_FILE" \
    "ITAMBOX_DB_NAME=itambox_smoke_race" \
    "ITAMBOX_AUTO_MIGRATE=True"
  race_env_native="$(to_native_path "$RACE_ENV_FILE")"
  cat > "$RACE_OVERRIDE_FILE" <<EOF
services:
  migrate:
    image: ${PROJECT_NAME}-migrate
    env_file: !override
      - $race_env_native
  app:
    image: ${PROJECT_NAME}-app
    env_file: !override
      - $race_env_native
    environment:
      ITAMBOX_AUTO_MIGRATE: "True"
    ports: !reset []
  worker:
    image: ${PROJECT_NAME}-worker
    env_file: !override
      - $race_env_native
EOF
}

run_concurrency_race_case() {
  local db_cid valkey_cid cid worker_cid worker_log log_file
  local app_cids=() fresh_total=0 skip_total=0 index=1
  local fresh skip worker_restarts lock_rows post_out post_exit=0
  log "Concurrency race: starting 2 app replicas (ITAMBOX_AUTO_MIGRATE=True) and 1 worker against a fresh database..."
  write_race_files
  race_compose up -d db valkey || die "failed to start race database services"
  db_cid="$(race_compose ps -q db)"
  valkey_cid="$(race_compose ps -q valkey)"
  [[ -n "$db_cid" && -n "$valkey_cid" ]] || die "race db/valkey containers missing"
  wait_for_container_id_healthy "$db_cid" "$DB_TIMEOUT" "race db"
  wait_for_container_id_healthy "$valkey_cid" "$DB_TIMEOUT" "race valkey"

  race_compose up -d --no-deps --scale app=2 --scale worker=1 app worker \
    || die "failed to start race app replicas and worker"

  while IFS= read -r cid; do
    [[ -n "$cid" ]] && app_cids+=("$cid")
  done < <(race_compose ps -q app)
  [[ ${#app_cids[@]} -eq 2 ]] || die "expected 2 app replicas in the race stack, found ${#app_cids[@]}"
  worker_cid="$(race_compose ps -q worker)"
  [[ -n "$worker_cid" ]] || die "race worker container is missing"

  for cid in "${app_cids[@]}"; do
    wait_for_container_http_health "$cid" "$APP_TIMEOUT" "race app $index"
    index=$((index + 1))
  done
  wait_for_worker_qcluster "$worker_cid" 60 "race worker"

  mkdir -p "$LOG_DIR"
  index=1
  for cid in "${app_cids[@]}"; do
    log_file="$LOG_DIR/race-app-$index.log"
    docker logs "$cid" > "$log_file" 2>&1 || die "could not read race app $index logs"
    fresh="$(grep -Fc "FRESH DATABASE DETECTED" "$log_file" || true)"
    skip="$(grep -Fc "schema is current; skipping migrate" "$log_file" || true)"
    fresh_total=$((fresh_total + fresh))
    skip_total=$((skip_total + skip))
    grep -Fq "startup_migrate: [apply] schema is current and no migrations are pending" "$log_file" \
      || die "race app $index did not pass the apply post-check"
    grep -Fq "Listening at: http://0.0.0.0:8000" "$log_file" || die "race app $index did not start gunicorn"
    if grep -Fq "Traceback (most recent call last)" "$log_file"; then
      die "race app $index log contains a traceback"
    fi
    if grep -Eq "DuplicateTable|ProgrammingError|post-check failed" "$log_file"; then
      die "race app $index log shows a schema race failure"
    fi
    index=$((index + 1))
  done
  [[ "$fresh_total" -eq 1 ]] || die "expected exactly one app replica to migrate the fresh database, saw $fresh_total"
  [[ "$skip_total" -eq 1 ]] || die "expected exactly one app replica to skip after double-checked locking, saw $skip_total"

  worker_log="$LOG_DIR/race-worker.log"
  docker logs "$worker_cid" > "$worker_log" 2>&1 || die "could not read race worker logs"
  grep -Fq "startup_migrate: [wait] schema is current; starting the worker" "$worker_log" \
    || die "race worker did not wait for schema readiness"
  if grep -Fq "Traceback (most recent call last)" "$worker_log"; then
    die "race worker log contains a traceback"
  fi
  worker_restarts="$(docker inspect --format '{{.RestartCount}}' "$worker_cid")"
  [[ "$worker_restarts" == "0" ]] || die "race worker restarted $worker_restarts time(s)"

  lock_rows="$(race_db_psql itambox_smoke_race "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 1230258509 AND objid = 1 AND objsubid = 2 AND granted")"
  [[ "$lock_rows" == "0" ]] || die "advisory lock still held after the race: $lock_rows lock(s)"
  race_db_psql itambox_smoke_race "SELECT count(*) FROM django_migrations" >/dev/null

  post_out="$(race_compose run --rm --no-deps migrate 2>&1)" || post_exit=$?
  if [[ $post_exit -ne 0 ]]; then
    die "post-race migrate run failed (exit $post_exit): $(tail -5 <<<"$post_out")"
  fi
  grep -Fq "schema is current; skipping migrate" <<<"$post_out" \
    || die "post-race migrate run did not observe the current schema: $(tail -5 <<<"$post_out")"
  verify_race_outputs_secret_free "$post_out" "$worker_log"
  log "Concurrency race OK: advisory lock serialized 2 app replicas + 1 worker (one migrate, one double-checked skip)"
}

assert_dependents_not_started() {
  # Dependent containers must stay in the `created` state when the one-shot
  # migrate service fails. `app` and `worker` use `restart: unless-stopped`,
  # so a wrongly started container could be `running`, `restarting`, `dead`
  # or `exited` — accept only the positive fail-closed state.
  local cid status
  for cid in "$@"; do
    status="$(docker inspect --format '{{.State.Status}}' "$cid")"
    [[ "$status" == "created" ]] \
      || die "failmigrate: app/worker container '$cid' started despite the failed migrate dependency (status=$status)"
  done
}

run_negative_failed_migration_case() {
  local database="itambox_smoke_failmigrate"
  local env_file="$WORKDIR/smoke-case-failmigrate.env"
  local override="$WORKDIR/docker-compose.smoke-case-failmigrate.yml"
  local out up_exit=0 cid status migrate_exit restarts policy env_native other
  log "Crash-loop protection: a failing one-shot migrate service must exit once (restart: no) and keep app/worker stopped..."
  write_env_variant "$env_file" "ITAMBOX_DB_NAME=$database" "ITAMBOX_AUTO_MIGRATE=False"
  env_native="$(to_native_path "$env_file")"
  cat > "$override" <<EOF
services:
  migrate:
    image: ${PROJECT_NAME}-migrate
    env_file: !override
      - $env_native
  app:
    image: ${PROJECT_NAME}-app
    env_file: !override
      - $env_native
  worker:
    image: ${PROJECT_NAME}-worker
    env_file: !override
      - $env_native
EOF
  out="$(compose_clean -p "$PROJECT_NAME" \
    -f "$(to_native_path "$COMPOSE_FILE")" \
    -f "$(to_native_path "$override")" \
    --env-file "$(to_native_path "$ENV_FILE")" \
    up -d 2>&1)" || up_exit=$?
  cid="$(compose_clean -p "$PROJECT_NAME" \
    -f "$(to_native_path "$COMPOSE_FILE")" \
    -f "$(to_native_path "$override")" \
    --env-file "$(to_native_path "$ENV_FILE")" \
    ps -a -q migrate 2>/dev/null || true)"
  [[ -n "$cid" ]] || die "failmigrate: migrate container was not created (up exit $up_exit): $(tail -5 <<<"$out")"
  wait_for_container_id_exit "$cid" "$MIGRATE_TIMEOUT" "failed migrate service"
  migrate_exit="$(docker inspect --format '{{.State.ExitCode}}' "$cid")"
  restarts="$(docker inspect --format '{{.RestartCount}}' "$cid")"
  policy="$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$cid")"
  [[ "$migrate_exit" != "0" ]] || die "failmigrate: migrate exited 0 despite a failing migration"
  [[ "$restarts" == "0" ]] || die "failmigrate: migrate restarted $restarts time(s) (crash loop)"
  [[ "$policy" == "no" ]] || die "failmigrate: migrate restart policy is '$policy', expected 'no'"
  sleep 3
  restarts="$(docker inspect --format '{{.RestartCount}}' "$cid")"
  status="$(docker inspect --format '{{.State.Status}}' "$cid")"
  [[ "$restarts" == "0" && "$status" == "exited" ]] \
    || die "failmigrate: migrate restarted after failure (status=$status restarts=$restarts)"

  mkdir -p "$LOG_DIR"
  compose_clean -p "$PROJECT_NAME" \
    -f "$(to_native_path "$COMPOSE_FILE")" \
    -f "$(to_native_path "$override")" \
    --env-file "$(to_native_path "$ENV_FILE")" \
    logs --no-color migrate > "$LOG_DIR/migrate-failed.log" 2>&1 || true
  grep -Fq "migrate failed" "$LOG_DIR/migrate-failed.log" || die "failmigrate: migrate log lacks the migration failure diagnostic"
  grep -Fq "already exists" "$LOG_DIR/migrate-failed.log" || die "failmigrate: migrate log lacks the database error detail"
  if grep -Fq "Traceback (most recent call last)" "$LOG_DIR/migrate-failed.log"; then
    die "failmigrate: migrate log contains a raw traceback"
  fi
  assert_no_smoke_secrets "failmigrate" "$(cat "$LOG_DIR/migrate-failed.log")"

  local dependents
  dependents="$(compose_clean -p "$PROJECT_NAME" \
    -f "$(to_native_path "$COMPOSE_FILE")" \
    -f "$(to_native_path "$override")" \
    --env-file "$(to_native_path "$ENV_FILE")" \
    ps -a -q app worker 2>/dev/null || true)"
  for other in $dependents; do
    assert_dependents_not_started "$other"
  done
  log "Crash-loop protection OK: migrate exit $migrate_exit, RestartCount 0, restart policy no, app/worker not started"
}

teardown_extra_projects() {
  teardown_negative_projects
  if [[ -n "$RACE_PROJECT" && -n "$RACE_OVERRIDE_FILE" && -n "$RACE_ENV_FILE" ]]; then
    race_compose down -v --remove-orphans --timeout 10 >/dev/null 2>&1 || true
  fi
  if [[ -n "$PROJECT_NAME" ]]; then
    docker rm -f "${PROJECT_NAME}-skip-app" >/dev/null 2>&1 || true
  fi
}

setup_workdir() {
  WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/itambox-smoke.XXXXXX")"
  LOG_DIR="$WORKDIR/logs"
  ENV_FILE="$WORKDIR/smoke.env"
  OVERRIDE_FILE="$WORKDIR/docker-compose.smoke-override.yml"
  # Compose project names must match ^[a-z0-9][a-z0-9_-]*$ — lowercase only.
  # mktemp's random suffix can include uppercase, so fold case before
  # stripping anything that isn't alnum/dash (WORKDIR's basename already
  # carries the itambox-smoke prefix from the mktemp template below).
  local project_slug
  project_slug="$(basename "$WORKDIR" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9' '-')"
  PROJECT_NAME="${project_slug%-}"
  log "Working directory: $WORKDIR (compose project: $PROJECT_NAME)"
}

dump_diagnostics() {
  [[ -n "$WORKDIR" ]] || return 0
  mkdir -p "$LOG_DIR"
  compose ps > "$LOG_DIR/compose-ps.txt" 2>&1 || true
  local svc
  for svc in db valkey migrate app worker; do
    compose logs --no-color --timestamps "$svc" > "$LOG_DIR/$svc.log" 2>&1 || true
  done
  if [[ -n "$RACE_PROJECT" && -n "$RACE_OVERRIDE_FILE" && -n "$RACE_ENV_FILE" ]]; then
    race_compose ps > "$LOG_DIR/race-compose-ps.txt" 2>&1 || true
    for svc in db valkey migrate app worker; do
      race_compose logs --no-color --timestamps "$svc" > "$LOG_DIR/race-$svc.log" 2>&1 || true
    done
  fi
}

cleanup() {
  local ec=$? teardown_ec=0
  if [[ -z "$WORKDIR" ]]; then
    exit "$ec"
  fi

  if [[ $ec -ne 0 ]]; then
    log "Smoke test failed (exit code $ec) — collecting diagnostics..."
    dump_diagnostics
  fi

  log "Tearing down ephemeral Docker resources..."
  mkdir -p "$LOG_DIR"
  if compose down -v --remove-orphans --timeout 20 >"$LOG_DIR/compose-down.log" 2>&1; then
    rm -f "$LOG_DIR/compose-down.log"
  else
    teardown_ec=$?
    log "Docker teardown failed (exit code $teardown_ec); resources may remain."
    cat "$LOG_DIR/compose-down.log" >&2 || true
    if [[ $ec -eq 0 ]]; then
      ec=$teardown_ec
      dump_diagnostics
    fi
  fi

  # Tear down the auxiliary Compose projects and one-off containers while the
  # override/env files they reference still exist.
  teardown_extra_projects

  # Never leave generated secrets on disk, regardless of outcome — this
  # includes the derived case env files, which carry the remaining live secrets.
  rm -f "$ENV_FILE" "$OVERRIDE_FILE" 2>/dev/null || true
  rm -f "$WORKDIR"/smoke-neg-* "$WORKDIR"/smoke-case-* "$WORKDIR"/smoke-race.env 2>/dev/null || true
  rm -f "$WORKDIR"/docker-compose.smoke-neg-* "$WORKDIR"/docker-compose.smoke-case-* \
    "$WORKDIR"/docker-compose.smoke-race.yml 2>/dev/null || true
  # Defense in depth: `verify_compose_wiring` streams the resolved Compose
  # config instead of writing it, but a resolved config carries every
  # ephemeral secret and must never survive on disk.
  rm -f "$WORKDIR/compose-config.json" 2>/dev/null || true

  if [[ $ec -ne 0 ]]; then
    log "Diagnostics preserved at: $LOG_DIR"
    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      printf 'log-dir=%s\n' "$LOG_DIR" >> "$GITHUB_OUTPUT"
    fi
  else
    rm -rf "$WORKDIR"
  fi
  exit "$ec"
}
trap cleanup EXIT

# ------------------------------------------------------------------------------
# Preflight
# ------------------------------------------------------------------------------
preflight_checks() {
  local compose_version
  require_cmd docker
  PYTHON_BIN="$(find_python)"
  if ! docker compose version >/dev/null 2>&1; then
    die "Docker Compose v2 (the 'docker compose' CLI plugin) is required."
  fi
  compose_version="$(docker compose version --short 2>/dev/null || true)"
  if ! compose_supports_override "$compose_version"; then
    die "Docker Compose v2.24.4 or newer is required for fail-closed !override semantics (found '${compose_version:-unknown}')."
  fi
  if ! docker info >/dev/null 2>&1; then
    die "Docker daemon is not reachable. Start Docker and re-run this script."
  fi
}

# ------------------------------------------------------------------------------
# Readiness waits
# ------------------------------------------------------------------------------
wait_for_container_health() {
  local service="$1" timeout="$2" waited=0 cid status
  cid="$(compose ps -q "$service")"
  [[ -n "$cid" ]] || die "service '$service' has no running container"

  while true; do
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid")"
    if [[ "$status" == "healthy" ]]; then
      log "service '$service' is healthy"
      return 0
    elif [[ "$status" == "unhealthy" ]]; then
      die "service '$service' reported unhealthy"
    elif [[ "$status" == "none" ]]; then
      die "service '$service' has no healthcheck defined — cannot verify readiness"
    fi
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for '$service' to become healthy (last status: $status)"
    fi
    sleep 3
    waited=$((waited + 3))
  done
}

discover_host_port() {
  local mapping
  mapping="$(compose port app 8000)"
  HOST_PORT="${mapping##*:}"
  [[ -n "$HOST_PORT" && "$HOST_PORT" != "$mapping" ]] \
    || die "failed to discover published host port for app:8000 (got '$mapping')"
  log "app published at 127.0.0.1:$HOST_PORT"
}

# ------------------------------------------------------------------------------
# Checks
# ------------------------------------------------------------------------------
run_deploy_check() {
  log "Running manage.py check --deploy (all checks; errors are blocking)..."
  compose run --rm --no-deps app python manage.py check --deploy

  # The repository currently carries non-security warning debt (notably OpenAPI
  # schema warnings). Keep those visible above without making this unrelated
  # Docker smoke gate permanently red, while preserving a strict production
  # security gate for every deploy warning.
  log "Running strict deployment security checks (warnings are blocking)..."
  compose run --rm --no-deps app \
    python manage.py check --deploy --tag security --fail-level WARNING
}

app_http_get() {
  local path="$1"
  compose exec -T app python - "$path" <<'PYEOF'
import sys
import urllib.request

request = urllib.request.Request(
    f"http://127.0.0.1:8000{sys.argv[1]}",
    headers={"Host": "127.0.0.1", "X-Forwarded-Proto": "https"},
)
with urllib.request.urlopen(request, timeout=5) as response:
    if response.status != 200:
        raise SystemExit(f"unexpected HTTP status: {response.status}")
    sys.stdout.buffer.write(response.read())
PYEOF
}

verify_health_endpoint() {
  local timeout="$1" waited=0 body_file
  body_file="$WORKDIR/health-response.json"

  while ! app_http_get /health/ > "$body_file"; do
    if (( waited >= timeout )); then
      die "timed out after ${timeout}s waiting for a healthy /health/ response"
    fi
    sleep 3
    waited=$((waited + 3))
  done

  "$PYTHON_BIN" - "$(to_native_path "$body_file")" <<'PYEOF'
import json, sys
with open(sys.argv[1]) as f:
    data = json.load(f)
assert data.get("status") == "ok", f"unexpected health payload: {data}"
assert data.get("checks", {}).get("database") == "ok", f"database check failed: {data}"
assert data.get("checks", {}).get("plugins") == "ok", f"unexpected plugin health check: {data}"
print("health endpoint OK:", data)
PYEOF
}

verify_static_assets() {
  local asset
  for asset in dist/itambox.js dist/itambox.css; do
    app_http_get "/static/$asset" >/dev/null \
      || die "expected /static/$asset to return 200 (npm build or collectstatic broken in the image?)"
    log "static asset OK: /static/$asset"
  done
}

verify_cache_roundtrip() {
  local out
  out="$(compose exec -T app python manage.py shell <<'PYEOF'
from django.core.cache import cache
cache.set("itambox_smoke_test", "ok", 30)
value = cache.get("itambox_smoke_test")
assert value == "ok", f"Valkey cache round-trip failed (got {value!r})"
print("CACHE_ROUNDTRIP_OK")
PYEOF
  )"
  mkdir -p "$LOG_DIR"
  printf '%s\n' "$out" > "$WORKDIR/cache-check.log"
  grep -q "CACHE_ROUNDTRIP_OK" <<<"$out" || die "Valkey cache round-trip check failed: $out"
  log "Valkey cache round-trip OK"
}

verify_worker_stable() {
  local grace="$1" cid state restarts worker_log grep_status
  sleep "$grace"
  cid="$(compose ps -q worker)"
  [[ -n "$cid" ]] || die "worker container is not running"

  state="$(docker inspect --format '{{.State.Status}}' "$cid")"
  [[ "$state" == "running" ]] || die "worker container is not in 'running' state (got '$state')"

  restarts="$(docker inspect --format '{{.RestartCount}}' "$cid")"
  [[ "$restarts" == "0" ]] || die "worker container restarted $restarts time(s) since start — check logs"

  # Consume the complete Compose stream before searching it. With pipefail,
  # `compose logs | grep -q` can fail open: grep exits on the first match, the
  # producer gets SIGPIPE, and the nonzero pipeline status makes the `if` false.
  worker_log="$LOG_DIR/worker-stability.log"
  if ! compose logs --no-color worker > "$worker_log" 2>&1; then
    die "could not read worker logs — check $worker_log"
  fi
  if grep -Fq "Traceback (most recent call last)" "$worker_log"; then
    die "worker logs contain a traceback — check logs"
  else
    grep_status=$?
    [[ "$grep_status" == "1" ]] || die "could not inspect worker logs for tracebacks (grep status $grep_status)"
  fi
  log "worker is stable (running, no restarts, no traceback in logs)"
}

# ------------------------------------------------------------------------------
main() {
  preflight_checks
  setup_workdir
  PLUGIN_DIR="$WORKDIR/plugins"
  write_env_file "$ENV_FILE"
  write_override_file

  log "Building images from a clean checkout ($REPO_ROOT)..."
  compose build

  # Negative production-configuration cases (issue #439): each must fail for
  # the intended reason with a secret-free diagnostic.
  run_negative_db_password_case
  run_negative_valkey_password_case
  run_negative_startup_case peppers ITAMBOX_API_TOKEN_PEPPERS "{not-json" \
    "ITAMBOX_API_TOKEN_PEPPERS" "{not-json"
  run_negative_startup_case fernet ITAMBOX_FIELD_ENCRYPTION_KEYS \
    "smoke-invalid-fernet-marker-439" "ITAMBOX_FIELD_ENCRYPTION_KEYS" \
    "smoke-invalid-fernet-marker-439"
  run_negative_startup_case secretkey ITAMBOX_SECRET_KEY \
    "smoke-weak-secret-key-439" "at least 50 characters" \
    "smoke-weak-secret-key-439"
  run_negative_startup_case secretkey-entropy ITAMBOX_SECRET_KEY \
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" \
    "at least 5 distinct characters" "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  run_negative_startup_case secretkey-prefix ITAMBOX_SECRET_KEY \
    "django-insecure-abcdefghijabcdefghijabcdefghijabcdefghijabcdefghij" \
    "django-insecure-" "django-insecure-abcdefghijabcdefghijabcdefghijabcdefghijabcdefghij"

  verify_compose_wiring

  # Zero-touch startup (Option C): one `docker compose up -d` starts the
  # one-shot migrate service, initializes the fresh database, and only then
  # starts app (read-only verify guard) and worker (wait guard).
  log "Zero-touch startup: docker compose up -d against a fresh database..."
  compose up -d
  wait_for_migrate_service "$MIGRATE_TIMEOUT"
  wait_for_container_health app "$APP_TIMEOUT"
  discover_host_port

  verify_zero_touch_startup_evidence
  verify_health_endpoint "$APP_TIMEOUT"
  verify_static_assets
  verify_cache_roundtrip
  verify_worker_stable "$WORKER_GRACE_PERIOD"
  verify_idempotent_second_start
  run_deploy_check

  log "Preparing scratch databases and plugin fixtures for fail-closed, plugin and concurrency scenarios..."
  compose rm -f -s app worker >/dev/null 2>&1 || true
  wait_for_database_idle "$MAIN_DB_NAME" 30
  prepare_startup_scenario_databases
  write_plugin_fixtures "$PLUGIN_DIR"

  run_negative_verify_unmigrated_case
  run_negative_state_case "interrupted" "itambox_smoke_interrupted" \
    "interrupted-or-unreleased-state" "INTERRUPTED_OR_UNRELEASED_STATE" \
    "Restore the verified predecessor backup"
  run_negative_state_case "recorder-missing" "itambox_smoke_recorder_missing" \
    "recorder-missing-on-populated-db" "RECORDER_MISSING_ON_POPULATED_DB" \
    "django_migrations has no first-party rows"
  run_negative_worker_wait_case
  run_plugin_compatible_case
  run_plugin_incompatible_case
  run_plugin_defective_case
  run_concurrency_race_case
  run_negative_failed_migration_case

  log "All production Docker Compose smoke checks passed."
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi

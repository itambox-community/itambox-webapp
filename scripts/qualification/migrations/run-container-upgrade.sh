#!/usr/bin/env bash
# Real container-to-container upgrade qualification for the immediate predecessor.
#
# Restores the digest-pinned predecessor fixture into a disposable PostgreSQL 18
# container, verifies the published predecessor image accepts the database,
# then starts the candidate image through its real entrypoint with
# ITAMBOX_AUTO_MIGRATE=True (startup_migrate --mode=apply behind the PostgreSQL
# advisory lock, then gunicorn) and checks the /health/ endpoint. A follow-up
# one-shot `migrate` container must recognize the current schema and skip work.
#
# Environment:
#   ITAMBOX_UPGRADE_PREDECESSOR_IMAGE  digest-pinned published image, e.g.
#                                      ghcr.io/itambox-community/itambox-webapp:1.3.1@sha256:...
#   ITAMBOX_UPGRADE_CANDIDATE_IMAGE    local candidate image (default: itambox:upgrade-candidate)
#   ITAMBOX_UPGRADE_POSTGRES_IMAGE     digest-pinned PostgreSQL 18 image
#   ITAMBOX_UPGRADE_FIXTURE            predecessor SQL fixture (default: fixtures/v1.3.1.sql.gz)
#   ITAMBOX_UPGRADE_EVIDENCE           evidence directory

set -Eeuo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
qualification_root="$(cd "$here/.." && pwd)"
helpers="$qualification_root/upgrade_qualification"
repo="${ITAMBOX_QUALIFICATION_REPO:-$(git -C "$here" rev-parse --show-toplevel)}"
fixtures_dir="${ITAMBOX_QUALIFICATION_FIXTURES:-$qualification_root/fixtures}"
fixture="${ITAMBOX_UPGRADE_FIXTURE:-$fixtures_dir/v1.3.1.sql.gz}"

predecessor_image="${ITAMBOX_UPGRADE_PREDECESSOR_IMAGE:-}"
candidate_image="${ITAMBOX_UPGRADE_CANDIDATE_IMAGE:-itambox:upgrade-candidate}"
postgres_image="${ITAMBOX_UPGRADE_POSTGRES_IMAGE:-}"
[[ "$predecessor_image" == *@sha256:* ]] || { echo "ITAMBOX_UPGRADE_PREDECESSOR_IMAGE must be digest-pinned" >&2; exit 2; }
[[ "$postgres_image" == *@sha256:* ]] || { echo "ITAMBOX_UPGRADE_POSTGRES_IMAGE must be digest-pinned" >&2; exit 2; }
[[ -f "$fixture" ]] || { echo "predecessor fixture is missing: $fixture" >&2; exit 2; }
command -v docker >/dev/null || { echo "docker is required" >&2; exit 2; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 2; }
command -v curl >/dev/null || { echo "curl is required" >&2; exit 2; }

run_id="$(date -u +%Y%m%d%H%M%S)-$$"
evidence="${ITAMBOX_UPGRADE_EVIDENCE:-${TMPDIR:-/tmp}/itambox-container-upgrade}/container-$run_id"
mkdir -p "$evidence"
evidence="$(cd "$evidence" && pwd)"
project="itaqual${run_id//[^a-zA-Z0-9]/}"
network="${project}-net"
db_container="${project}-db"
app_container="${project}-app"
db_password="itambox-qualification-db-password"
db_name="itambox_upgrade"
env_file="$evidence/container.env"
port="${ITAMBOX_UPGRADE_PORT:-18080}"

cleanup() {
  local rc=$?
  docker rm -f "$app_container" "$db_container" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
  printf 'run_id=%s\nexit_code=%s\n' "$run_id" "$rc" > "$evidence/cleanup.txt"
  exit "$rc"
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

python3 "$helpers/canary_env.py" --format dotenv --output "$env_file" --media-root "$evidence/media"
# The runtime images ship production dependencies only, so run the real
# production settings with synthetic qualification secrets. Disable the HTTPS
# redirect/MFA so the loopback health probe can reach /health/ directly.
sed -i 's/^ITAMBOX_ENV=dev$/ITAMBOX_ENV=prod/' "$env_file"
{
  echo "ITAMBOX_DB_HOST=${db_container}"
  echo "ITAMBOX_DB_PORT=5432"
  echo "ITAMBOX_DB_USER=itambox"
  echo "ITAMBOX_DB_PASSWORD=${db_password}"
  echo "ITAMBOX_DB_NAME=${db_name}"
  echo "ITAMBOX_DB_SSLMODE=disable"
  echo "ITAMBOX_ALLOWED_HOSTS=localhost,127.0.0.1"
  echo "ITAMBOX_SECURE_SSL_REDIRECT=False"
  echo "ITAMBOX_TRUST_PROXY_HEADERS=False"
  echo "ITAMBOX_REQUIRE_MFA=False"
} >> "$env_file"

generation="$(python3 "$helpers/fixture_manifest.py" get v1.3.1 generation --fixture-dir "$fixtures_dir")"
[[ -n "$generation" ]] || fail "fixture manifest has no generation for v1.3.1"

echo "== starting PostgreSQL container =="
docker network create "$network" >/dev/null
docker run -d --name "$db_container" --network "$network" \
  -e POSTGRES_USER=itambox \
  -e POSTGRES_PASSWORD="$db_password" \
  -e POSTGRES_DB="$db_name" \
  "$postgres_image" >/dev/null

ready=false
for _ in $(seq 1 60); do
  if docker exec "$db_container" pg_isready -U itambox -d "$db_name" >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 1
done
[[ "$ready" == true ]] || fail "PostgreSQL container did not become ready"

echo "== restoring v1.3.1 predecessor fixture =="
gzip -dc "$fixture" | docker exec -i "$db_container" \
  psql -U itambox -d "$db_name" -v ON_ERROR_STOP=1 -q >/dev/null
tenant_count="$(docker exec "$db_container" \
  psql -U itambox -d "$db_name" -X -t -A -c "SELECT count(*) FROM organization_tenant WHERE id = 9001")"
[[ "$tenant_count" == "1" ]] || fail "restored predecessor database does not contain the canary tenant"

echo "== verifying the published predecessor image accepts the database =="
set +e
docker run --rm --network "$network" --env-file "$env_file" --entrypoint python \
  "$predecessor_image" manage.py migrate --noinput > "$evidence/predecessor-migrate.log" 2>&1
predecessor_rc=$?
set -e
if [[ "$predecessor_rc" -ne 0 ]]; then
  tail -n 40 "$evidence/predecessor-migrate.log" >&2 || true
  fail "predecessor image could not run manage.py migrate against its fixture"
fi

echo "== starting candidate image through the auto-migrate entrypoint =="
docker run -d --name "$app_container" --network "$network" --env-file "$env_file" \
  -e ITAMBOX_AUTO_MIGRATE=True \
  -p "127.0.0.1:${port}:8000" \
  "$candidate_image" web >/dev/null

healthy=false
for _ in $(seq 1 90); do
  if curl -fsS "http://127.0.0.1:${port}/health/" > "$evidence/health.json" 2>/dev/null; then
    healthy=true
    break
  fi
  if ! docker ps --format '{{.Names}}' | grep -Fxq "$app_container"; then
    break
  fi
  sleep 2
done
docker logs "$app_container" > "$evidence/candidate-web.log" 2>&1 || true
if [[ "$healthy" != true ]]; then
  tail -n 60 "$evidence/candidate-web.log" >&2 || true
  fail "candidate web container did not become healthy"
fi
grep -Fq '"status": "ok"' "$evidence/health.json" || fail "health endpoint did not report status ok"
grep -Fq "upgrade-ready from schema generation $generation" "$evidence/candidate-web.log" \
  || fail "candidate entrypoint did not log the recognized predecessor generation $generation"
grep -Fq "schema is current and no migrations are pending" "$evidence/candidate-web.log" \
  || fail "candidate entrypoint did not log the successful post-check"

echo "== verifying idempotent migrate service =="
set +e
docker run --rm --network "$network" --env-file "$env_file" \
  "$candidate_image" migrate > "$evidence/candidate-migrate.log" 2>&1
migrate_rc=$?
set -e
if [[ "$migrate_rc" -ne 0 ]]; then
  tail -n 40 "$evidence/candidate-migrate.log" >&2 || true
  fail "candidate migrate command failed"
fi
grep -Fq "schema is current; skipping migrate" "$evidence/candidate-migrate.log" \
  || fail "second migrate run did not recognize the current schema"

echo "== verifying postflight on the container-upgraded database =="
set +e
docker run --rm --network "$network" --env-file "$env_file" \
  "$candidate_image" python manage.py migration_baseline_preflight --mode=postflight --format=json \
  > "$evidence/postflight.json" 2> "$evidence/postflight.err"
postflight_rc=$?
set -e
if [[ "$postflight_rc" -ne 0 ]]; then
  cat "$evidence/postflight.err" >&2 || true
  fail "postflight preflight failed after the container upgrade"
fi
python3 "$helpers/assert_preflight.py" "$evidence/postflight.json" --state current --exit-code 0 --mode postflight

curl -fsS "http://127.0.0.1:${port}/health/" > "$evidence/health-final.json"
grep -Fq '"status": "ok"' "$evidence/health-final.json" || fail "health endpoint was not healthy after postflight"

echo
echo "CONTAINER_UPGRADE_PASS evidence=$evidence predecessor=$predecessor_image generation=$generation"

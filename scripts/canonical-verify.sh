#!/usr/bin/env bash
# Canonical ITAMbox verification runner.
#
# Executes the blocking CI checks against one repository checkout, in the same
# order and with the same commands the workflows use, and records every step
# (PASS, FAIL, SKIPPED, UNAVAILABLE) together with its log file. It exists
# because ad-hoc workspaces are not a verification environment: the complete
# backend suite and the coverage certification need more than the 2.5 GiB
# cgroup limit that killed earlier attempts, and the Docker-dependent checks
# need a Docker daemon.
#
# Recommended use via the canonical stack (see VERIFICATION.md):
#   docker compose -f docker-compose.verify.yml run --rm verify
#
# Direct use on a Linux host with a repository checkout and PostgreSQL 18
# reachable through the ITAMBOX_DB_* variables:
#   scripts/canonical-verify.sh [options]
#
# Options:
#   --repo DIR        Repository checkout (default: parent of this script)
#   --artifacts DIR   Output directory (default: <repo>/artifacts/canonical)
#   --phases LIST     Comma-separated subset of:
#                     gates,backend,lint,docs,frontend,security,docker,pg16,qualification
#                     Default: gates,backend,lint,docs,frontend,security,docker
#   --base-ref REF    Also run the differential coverage gate against REF
#                     (only meaningful for a change set, not for a release tag)
#   --list-phases     Print the available phases and exit
#   -h, --help        Print this help and exit
#
# Environment:
#   ITAMBOX_DB_NAME, ITAMBOX_DB_USER, ITAMBOX_DB_PASSWORD, ITAMBOX_DB_HOST,
#   ITAMBOX_DB_PORT, ITAMBOX_DB_SSLMODE  PostgreSQL target (CI uses
#                     itambox_ci / itambox_ci / itambox_ci / postgres:5432).
#   PYTEST_WORKERS    xdist worker count for the parallel lane (default: auto,
#                     which is what CI runs). Lower it on a host below the
#                     documented 8 GiB so branch coverage measurement stays
#                     inside the memory limit; the test partition is unchanged.
#   GH_TOKEN          Optional read access for the architecture issue-state
#                     refresh; without it that one step records UNAVAILABLE.
#
# Exit status: 0 when every executed check passed, 1 when at least one check
# failed, 2 when the environment does not satisfy the canonical requirements.
#
# The runner never writes to application code, baselines, workflows or secrets.
# It writes only inside --artifacts plus the git-ignored local tool state the
# checks themselves create (.venv, node_modules, build output).

set -Eeuo pipefail

ALL_PHASES="gates backend lint docs frontend security docker pg16 qualification"
DEFAULT_PHASES="gates backend lint docs frontend security docker"
# Distinct from any tool exit code: pytest itself exits 3 on an internal error.
UNAVAILABLE_RC=42

REPO=""
ARTIFACTS=""
PHASES=""
BASE_REF=""
PY_BIN="${PYTHON:-python3.12}"

usage() {
  sed -n '2,47p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --artifacts) ARTIFACTS="$2"; shift 2 ;;
    --phases) PHASES="$2"; shift 2 ;;
    --base-ref) BASE_REF="$2"; shift 2 ;;
    --list-phases) printf '%s\n' $ALL_PHASES; exit 0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "canonical-verify: unknown argument: $1" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -n "$REPO" ] || REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
[ -d "$REPO/.git" ] || [ -f "$REPO/.git" ] || {
  echo "canonical-verify: $REPO is not a git checkout; pass --repo" >&2
  exit 2
}
REPO="$(cd "$REPO" && pwd)"
# Mounted checkouts inside a container are owned by the host user while the
# runner executes as root (or another user), which git refuses as dubious
# ownership. Trust exactly the checkout being verified; the container's global
# git config is ephemeral and the repository's own config is untouched.
if ! git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
  git config --global --add safe.directory "$REPO" || true
fi
[ -n "$ARTIFACTS" ] || ARTIFACTS="$REPO/artifacts/canonical"
mkdir -p "$ARTIFACTS/logs" "$ARTIFACTS/openapi"
ARTIFACTS="$(cd "$ARTIFACTS" && pwd)"

PHASES="${PHASES:-$DEFAULT_PHASES}"
for phase in ${PHASES//,/ }; do
  case " $ALL_PHASES " in
    *" $phase "*) ;;
    *) echo "canonical-verify: unknown phase: $phase (available: $ALL_PHASES)" >&2; exit 2 ;;
  esac
done

export ITAMBOX_ENV="${ITAMBOX_ENV:-dev}"
export ITAMBOX_DB_NAME="${ITAMBOX_DB_NAME:-itambox_ci}"
export ITAMBOX_DB_USER="${ITAMBOX_DB_USER:-itambox_ci}"
export ITAMBOX_DB_PASSWORD="${ITAMBOX_DB_PASSWORD:-itambox_ci}"
export ITAMBOX_DB_HOST="${ITAMBOX_DB_HOST:-postgres}"
export ITAMBOX_DB_PORT="${ITAMBOX_DB_PORT:-5432}"
export ITAMBOX_DB_SSLMODE="${ITAMBOX_DB_SSLMODE:-disable}"
export PY_BIN REPO ARTIFACTS

LOGS_DIR="$ARTIFACTS/logs"
SUMMARY_TSV="$ARTIFACTS/summary.tsv"
SUMMARY_MD="$ARTIFACTS/summary.md"
: >"$SUMMARY_TSV"
STEP_INDEX=0
FAILED=0

has_phase() {
  local normalized
  normalized=",$(printf '%s' "$PHASES" | tr ' ' ',' | tr -s ','),"
  case "$normalized" in
    *",$1,"*) return 0 ;;
    *) return 1 ;;
  esac
}

record() {
  # record STATUS NAME DURATION LOG
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" >>"$SUMMARY_TSV"
  case "$1" in
    FAIL) FAILED=$((FAILED + 1)) ;;
  esac
}

run_step() {
  local name="$1" fn="$2"
  STEP_INDEX=$((STEP_INDEX + 1))
  local slug log rc started elapsed
  slug="$(printf '%02d' "$STEP_INDEX")-$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]' | tr ' /:' '---' | tr -cd 'a-z0-9._-')"
  log="$LOGS_DIR/${slug}.log"
  {
    printf '### step: %s\n' "$name"
    printf '### definition:\n'
    declare -f "$fn"
    printf '### output:\n'
  } >"$log"
  printf '[%02d] %-52s ' "$STEP_INDEX" "$name"
  started=$SECONDS
  # Re-enable fail-fast inside the step subshell: without `set -Eeuo pipefail`
  # a multi-command step returns only the status of its last command and an
  # earlier failure would be reported as PASS.
  set +e
  ( set -Eeuo pipefail; cd "$REPO" && "$fn" ) >>"$log" 2>&1
  rc=$?
  set -e
  elapsed=$((SECONDS - started))
  if [ "$rc" -eq 0 ]; then
    record PASS "$name" "$elapsed" "$log"
    printf 'PASS (%ss)\n' "$elapsed"
  elif [ "$rc" -eq "$UNAVAILABLE_RC" ]; then
    record UNAVAILABLE "$name" "$elapsed" "$log"
    printf 'UNAVAILABLE (%ss): %s\n' "$elapsed" "$(tail -n 1 "$log")"
  else
    record FAIL "$name" "$elapsed" "$log"
    printf 'FAIL rc=%s (%ss) -> %s\n' "$rc" "$elapsed" "$log"
  fi
  # Never return non-zero: call sites run as plain statements so the subshell
  # keeps fail-fast semantics (bash ignores `set -e` inside a function invoked
  # as a condition or after `||`). Parse the outcome with step_passed.
  LAST_STEP_RC="$rc"
  return 0
}

step_passed() {
  [ "${LAST_STEP_RC:-1}" -eq 0 ]
}

skip_step() {
  local name="$1" reason="$2"
  STEP_INDEX=$((STEP_INDEX + 1))
  printf '[%02d] %-52s SKIPPED: %s\n' "$STEP_INDEX" "$name" "$reason"
  record SKIPPED "$name" 0 "$reason"
}

unavailable_step() {
  local name="$1" reason="$2"
  STEP_INDEX=$((STEP_INDEX + 1))
  printf '[%02d] %-52s UNAVAILABLE: %s\n' "$STEP_INDEX" "$name" "$reason"
  record UNAVAILABLE "$name" 0 "$reason"
}

# ---------------------------------------------------------------------------
# Preconditions and environment record
# ---------------------------------------------------------------------------

require_environment() {
  if ! command -v "$PY_BIN" >/dev/null 2>&1; then
    echo "canonical-verify: Python 3.12 is required but '$PY_BIN' was not found (set PYTHON=...)" >&2
    exit 2
  fi
  local py_version uv_version
  py_version="$("$PY_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
  if [ "$py_version" != "3.12" ]; then
    echo "canonical-verify: Python 3.12 is the canonical interpreter; found $("$PY_BIN" --version 2>&1) at $(command -v "$PY_BIN")" >&2
    exit 2
  fi
  if ! command -v uv >/dev/null 2>&1; then
    echo "canonical-verify: uv 0.14.0 is required but uv was not found" >&2
    exit 2
  fi
  uv_version="$(uv --version | awk '{print $2}')"
  if [ "$uv_version" != "0.14.0" ]; then
    echo "canonical-verify: uv 0.14.0 is required (pyproject.toml required-version); found uv $uv_version" >&2
    exit 2
  fi
}

step_environment() {
  echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "hostname: $(hostname)"
  echo "uname: $(uname -srmo)"
  echo "python: $("$PY_BIN" --version 2>&1) ($(command -v "$PY_BIN"))"
  echo "uv: $(uv --version)"
  echo "node: $(node --version 2>/dev/null || echo missing)"
  echo "npm: $(npm --version 2>/dev/null || echo missing)"
  echo "git: $(git --version)"
  echo "docker: $(docker --version 2>/dev/null || echo missing)"
  echo "compose: $(docker compose version 2>/dev/null || echo missing)"
  echo "cpus: $(nproc 2>/dev/null || echo unknown)"
  echo "memory: $(free -h 2>/dev/null | awk '/^Mem:/ {print $2}' || echo unknown)"
  echo "repo: $REPO"
  echo "git_head: $(git rev-parse HEAD)"
  echo "git_describe: $(git describe --tags --exact-match 2>/dev/null || echo none)"
  echo "git_tree: $(git rev-parse 'HEAD^{tree}')"
  echo "worktree_status:"
  git status --porcelain
}

# ---------------------------------------------------------------------------
# gates: bare-interpreter suites that need no dependencies or database
# ---------------------------------------------------------------------------

step_gates_tests() {
  "$PY_BIN" -m unittest discover --start-directory scripts/tests --top-level-directory . --pattern 'test_*.py'
}

step_gates_migration_audit() {
  "$PY_BIN" scripts/migration_audit.py --check
}

# ---------------------------------------------------------------------------
# backend: dependencies, typing, OpenAPI, migrations, both test lanes, gates
# ---------------------------------------------------------------------------

step_deps_lock() {
  uv lock --check
}

step_deps_sync() {
  uv sync --locked --group dev
}

step_native_bindings() {
  uv run --locked --no-sync python - <<'PY'
import ldap
import magic
import psycopg

print(ldap.__version__)
print(magic.from_buffer(b"ITAMBOX"))
assert psycopg.pq.__impl__ == "c", psycopg.pq.__impl__
print("psycopg", psycopg.__version__, psycopg.pq.__impl__)
PY
  xmlsec1 --version
}

step_typing() {
  PYTHONPATH= uv run --locked --no-sync python scripts/check_typing_policy.py
}

step_openapi() {
  PYTHONPATH= PYTHONHASHSEED=0 uv run --locked --no-sync python scripts/check_openapi_schema.py \
    --schema-output "$ARTIFACTS/openapi/schema.generated.yaml" \
    --diagnostics-output "$ARTIFACTS/openapi/diagnostics.generated.json"
}

step_makemigrations() {
  cd itambox
  uv run --locked --no-sync python manage.py makemigrations --check --dry-run
}

step_migrate() {
  cd itambox
  uv run --locked --no-sync python manage.py migrate --noinput
}

step_migration_preflight() {
  cd itambox
  uv run --locked --no-sync python manage.py migration_baseline_preflight --format=json
}

step_django_check() {
  cd itambox
  uv run --locked --no-sync python manage.py check
}

step_collect_node_ids() {
  cd itambox
  uv run --locked --no-sync pytest --collect-only -q \
    -o addopts="--tb=short -p no:warnings" 2>/dev/null \
    | awk -F'::' 'NF >= 2 { sub(/\.py$/, "", $1); gsub(/\//, ".", $1); if (NF == 2) { line = $1 "::" $2 } else { line = $1 "." $2; for (i = 3; i <= NF; i++) line = line "::" $i } print line }' \
    > "$ARTIFACTS/node-ids.txt"
  wc -l "$ARTIFACTS/node-ids.txt"
  test "$(wc -l < "$ARTIFACTS/node-ids.txt")" -gt 0
}

step_pytest_parallel() {
  cd itambox
  export COVERAGE_FILE="$ARTIFACTS/.coverage.parallel"
  uv run --locked --no-sync pytest \
    -o addopts="--tb=short -p no:warnings" \
    --create-db \
    -n "${PYTEST_WORKERS:-auto}" --dist=loadscope -m 'not serial_only' \
    --cov=. --cov-fail-under=0 \
    --cov-config=../pyproject.toml \
    --cov-report=term-missing:skip-covered \
    --cov-report=json:"$ARTIFACTS/coverage-parallel.json" \
    --junitxml="$ARTIFACTS/junit-parallel.xml" \
    --durations=25
}

step_pytest_serial() {
  cd itambox
  export COVERAGE_FILE="$ARTIFACTS/.coverage.serial"
  uv run --locked --no-sync pytest \
    -o addopts="--tb=short -p no:warnings" \
    --create-db \
    -m serial_only \
    --cov=. --cov-fail-under=0 \
    --cov-config=../pyproject.toml \
    --cov-report=term-missing:skip-covered \
    --cov-report=json:"$ARTIFACTS/coverage-serial-only.json" \
    --junitxml="$ARTIFACTS/junit-serial-only.xml" \
    --durations=25
}

step_combine_coverage() {
  cd itambox
  uv run --locked --no-sync coverage combine \
    --rcfile=../pyproject.toml \
    --data-file="$ARTIFACTS/.coverage.combined" \
    "$ARTIFACTS/.coverage.parallel" "$ARTIFACTS/.coverage.serial"
  uv run --locked --no-sync coverage json \
    --rcfile=../pyproject.toml \
    --data-file="$ARTIFACTS/.coverage.combined" \
    -o "$ARTIFACTS/coverage-lanes.json"
}

step_combined_coverage() {
  # Mirrors ci.yml `coverage-gates`: coverage-combined.json is the union of the
  # lanes plus qualification coverage when that data file exists; otherwise it
  # is the ordinary lane report. The global ratchet keeps reading
  # coverage-lanes.json, the differential gate reads coverage-combined.json.
  cd itambox
  if [ -s "$ARTIFACTS/.coverage.qualification" ]; then
    uv run --locked --no-sync coverage combine \
      --rcfile=../pyproject.toml \
      --data-file="$ARTIFACTS/.coverage.gates" \
      "$ARTIFACTS/.coverage.combined" "$ARTIFACTS/.coverage.qualification"
    uv run --locked --no-sync coverage json \
      --rcfile=../pyproject.toml \
      --data-file="$ARTIFACTS/.coverage.gates" \
      -o "$ARTIFACTS/coverage-combined.json"
  else
    cp "$ARTIFACTS/coverage-lanes.json" "$ARTIFACTS/coverage-combined.json"
  fi
}

step_xdist_matrix() {
  uv run --locked --no-sync python scripts/check_xdist_matrix.py \
    --xdist "$ARTIFACTS/junit-parallel.xml" \
    --serial "$ARTIFACTS/junit-serial-only.xml"
}

step_test_report() {
  uv run --locked --no-sync python scripts/check_test_report.py \
    --report "$ARTIFACTS/junit-parallel.xml" \
    --report "$ARTIFACTS/junit-serial-only.xml" \
    --expected-node-ids "$ARTIFACTS/node-ids.txt"
}

step_coverage_baseline() {
  uv run --locked --no-sync python scripts/check_coverage_baseline.py \
    --coverage-json "$ARTIFACTS/coverage-lanes.json"
}

step_diff_coverage() {
  uv run --locked --no-sync python scripts/check_diff_coverage.py \
    --base-ref "$BASE_REF" \
    --head-ref HEAD \
    --coverage-json "$ARTIFACTS/coverage-combined.json"
}

# ---------------------------------------------------------------------------
# lint: static gates and template/style policy
# ---------------------------------------------------------------------------

step_ruff_check() {
  uv run --locked --no-sync ruff check itambox scripts
}

step_ruff_format_check() {
  uv run --locked --no-sync ruff format --check itambox scripts
}

step_localization() {
  uv run --locked --no-sync python scripts/check_localization_catalog.py
  uv run --locked --no-sync python scripts/check_product_language.py
}

step_flake8_baseline() {
  uv run --locked --no-sync python scripts/check_flake8_baseline.py
}

step_local_imports() {
  uv run --locked --no-sync python scripts/check_local_imports.py
}

step_escape_hatches() {
  uv run --locked --no-sync python scripts/check_escape_hatches.py
}

step_image_pins() {
  uv run --locked --no-sync python scripts/check_image_pins.py
}

step_architecture() {
  uv run --locked --no-sync python scripts/check_architecture.py
}

step_architecture_issue_states() {
  if ! command -v gh >/dev/null 2>&1; then
    echo "GitHub CLI (gh) is not installed; the issue-state refresh is a CI-only step here."
    exit "$UNAVAILABLE_RC"
  fi
  if [ -z "${GH_TOKEN:-}" ] && ! gh auth status >/dev/null 2>&1; then
    echo "gh is not authenticated and GH_TOKEN is unset; the issue-state refresh needs read access to the tracking issues."
    exit "$UNAVAILABLE_RC"
  fi
  uv run --locked --no-sync python scripts/check_architecture.py --refresh-issue-states
  git diff --exit-code -- scripts/architecture_issue_states.json
}

step_exception_policy() {
  uv run --locked --no-sync python scripts/check_exception_policy.py
}

step_template_lint() {
  uv run --locked --no-sync python scripts/lint_templates.py --check --lint --statistics
}

step_inline_styles() {
  uv run --locked --no-sync python scripts/check_inline_styles.py
}

# ---------------------------------------------------------------------------
# docs
# ---------------------------------------------------------------------------

step_docs_build() {
  uv sync --locked --group dev --group docs
  cd itambox
  uv run --locked --no-sync mkdocs build --strict
}

# ---------------------------------------------------------------------------
# frontend (Node 26)
# ---------------------------------------------------------------------------

require_node26() {
  local version
  version="$(node --version 2>/dev/null || echo missing)"
  case "$version" in
    v26.*) ;;
    *) echo "Node.js 26 is required for the frontend checks; found $version"; exit 1 ;;
  esac
}

step_frontend_install() {
  require_node26
  cd itambox
  npm ci
}

step_frontend_unit_tests() {
  require_node26
  cd itambox
  npm run test:unit
}

step_frontend_build() {
  require_node26
  cd itambox
  npm run build:all
}

step_frontend_typecheck() {
  require_node26
  cd itambox
  npx tsc --noEmit
}

step_frontend_eslint() {
  require_node26
  cd itambox
  npx eslint static/src
}

step_frontend_stylelint() {
  require_node26
  cd itambox
  npm run lint:styles
}

# ---------------------------------------------------------------------------
# security: policy validation, Trivy dependency scan, Gitleaks history scan
# ---------------------------------------------------------------------------

SECURITY_TOOLS="$ARTIFACTS/security-tools"

step_security_policy() {
  "$PY_BIN" scripts/security_gate.py validate
  "$PY_BIN" -m unittest scripts.tests.test_security_gate
  bash -n scripts/install_security_tools.sh
}

step_security_install() {
  bash scripts/install_security_tools.sh "$SECURITY_TOOLS" trivy gitleaks
}

step_trivy_dependencies() {
  export PATH="$SECURITY_TOOLS:$PATH"
  for target in uv.lock itambox/package-lock.json itambox/tests/e2e/package-lock.json; do
    test -f "$target" || { echo "Canonical dependency input is missing: $target"; exit 2; }
  done
  trivy fs --quiet --scanners vuln --include-dev-deps \
    --format json --output "$SECURITY_TOOLS/trivy-dependencies.json" . \
    >"$SECURITY_TOOLS/trivy.stdout" 2>"$SECURITY_TOOLS/trivy.stderr"
  "$PY_BIN" scripts/security_gate.py trivy \
    --report "$SECURITY_TOOLS/trivy-dependencies.json" \
    --expect-target uv.lock \
    --expect-target itambox/package-lock.json \
    --expect-target itambox/tests/e2e/package-lock.json \
    --fail-on medium \
    --sarif "$SECURITY_TOOLS/trivy-dependencies.sarif"
}

step_gitleaks_allowlist() {
  export PATH="$SECURITY_TOOLS:$PATH"
  "$PY_BIN" -m unittest scripts.tests.test_gitleaks_allowlist -v
}

step_gitleaks_history() {
  export PATH="$SECURITY_TOOLS:$PATH"
  # Match security.yml: a scanner failure is not an empty report and must fail
  # the step instead of degrading to `[]` and a passing policy check.
  if ! gitleaks git . --log-opts="--all" --redact=100 \
    --report-format=json --report-path="$SECURITY_TOOLS/gitleaks.json" \
    --exit-code=0 --no-banner \
    >"$SECURITY_TOOLS/gitleaks.stdout" 2>"$SECURITY_TOOLS/gitleaks.stderr"; then
    echo "Gitleaks history scan failed to complete; its report cannot be trusted" >&2
    exit 2
  fi
  if [ ! -s "$SECURITY_TOOLS/gitleaks.json" ]; then
    printf '[]\n' >"$SECURITY_TOOLS/gitleaks.json"
  fi
  "$PY_BIN" scripts/security_gate.py gitleaks --report "$SECURITY_TOOLS/gitleaks.json"
}

# ---------------------------------------------------------------------------
# docker: smoke test, helper tests and image build (needs a Docker daemon)
# ---------------------------------------------------------------------------

docker_available() {
  command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

step_docker_versions() {
  docker version
  docker compose version
}

step_docker_helpers() {
  bash -n scripts/docker-smoke-test.sh
  bash -n scripts/tests/test_docker_smoke_helpers.sh
  bash scripts/tests/test_docker_smoke_helpers.sh
  uv run --locked --no-sync python - <<'PY'
import yaml

for path in (".github/workflows/docker-smoke.yml", "docker-compose.yml"):
    with open(path, encoding="utf-8") as handle:
        yaml.safe_load(handle)
    print(f"{path}: valid YAML")
PY
}

step_docker_image_build() {
  local version revision source
  version="$(uv run --locked --no-sync python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
  revision="$(git rev-parse HEAD)"
  # Always the canonical repository URL, never `git config remote.origin.url`:
  # a clone configured with embedded credentials would otherwise bake them into
  # the image label org.opencontainers.image.source (same value CI passes).
  source="https://github.com/itambox-community/itambox-webapp"
  docker build \
    --build-arg "ITAMBOX_VERSION=$version" \
    --build-arg "ITAMBOX_REVISION=$revision" \
    --build-arg "ITAMBOX_SOURCE=$source" \
    --tag "itambox:canonical-verify" \
    .
}

step_docker_smoke() {
  # The smoke test generates ephemeral secrets and passes them to Compose via
  # --env-file. Compose interpolates ${VAR} from the shell environment before
  # the env file, so the runner's own ITAMBOX_DB_* values would override the
  # generated smoke database password and make the app fail authentication.
  # CI runs this script in a job with no ITAMBOX_* environment; reproduce that.
  env \
    -u ITAMBOX_ENV \
    -u ITAMBOX_DB_NAME \
    -u ITAMBOX_DB_USER \
    -u ITAMBOX_DB_PASSWORD \
    -u ITAMBOX_DB_HOST \
    -u ITAMBOX_DB_PORT \
    -u ITAMBOX_DB_SSLMODE \
    ./scripts/docker-smoke-test.sh
}

# ---------------------------------------------------------------------------
# pg16: PostgreSQL 16 compatibility lane (dispatch-only in CI)
# ---------------------------------------------------------------------------

step_pg16_migrate() {
  cd itambox
  uv run --locked --no-sync python manage.py migrate --noinput
  uv run --locked --no-sync python manage.py migration_baseline_preflight --format=json
}

step_pg16_version() {
  cd itambox
  uv run --locked --no-sync python manage.py shell <<'PY'
from django.db import connection

with connection.cursor() as cursor:
    cursor.execute("SHOW server_version")
    version = cursor.fetchone()[0]
    cursor.execute("SELECT extversion FROM pg_extension WHERE extname = 'btree_gist'")
    extension = cursor.fetchone()

assert version.startswith("16."), f"expected PostgreSQL 16, got {version}"
assert extension is not None, "btree_gist is missing on PostgreSQL 16"
print(f"PostgreSQL {version} with btree_gist {extension[0]}")
PY
}

step_pg16_reservation_tests() {
  cd itambox
  uv run --locked --no-sync pytest assets/tests/test_sec_reservation.py -q
}

# ---------------------------------------------------------------------------
# qualification: migration rehearsals and full demo-seed qualification
# (CI runs this only when the change set requires it; dispatchable here)
# ---------------------------------------------------------------------------

step_qualification_migrations() {
  cd itambox
  export COVERAGE_FILE="$ARTIFACTS/.coverage.qualification"
  PYTHONPATH=. uv run --locked --no-sync python -m pytest ../scripts/qualification/migrations/ -q \
    --cov=. --cov-fail-under=0 --cov-config=../pyproject.toml \
    --cov-report=json:"$ARTIFACTS/coverage-qualification.json"
}

step_qualification_seed() {
  cd itambox
  export COVERAGE_FILE="$ARTIFACTS/.coverage.qualification"
  PYTHONPATH=. uv run --locked --no-sync python -m pytest ../scripts/qualification/seed/ -q \
    --cov=. --cov-append --cov-fail-under=0 --cov-config=../pyproject.toml \
    --cov-report=json:"$ARTIFACTS/coverage-qualification.json"
}

# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

require_environment

printf 'canonical-verify: repo=%s\n' "$REPO"
printf 'canonical-verify: artifacts=%s\n' "$ARTIFACTS"
printf 'canonical-verify: phases=%s\n' "$PHASES"
printf 'canonical-verify: database=%s@%s:%s/%s\n' "$ITAMBOX_DB_USER" "$ITAMBOX_DB_HOST" "$ITAMBOX_DB_PORT" "$ITAMBOX_DB_NAME"
echo

run_step "environment: record toolchain and checkout" step_environment

if has_phase gates; then
  run_step "gates: scripts/tests discovery suite" step_gates_tests
  run_step "gates: static migration audit" step_gates_migration_audit
fi

DEPS_OK=0
COVERAGE_OK=0
PARALLEL_OK=0
SERIAL_OK=0
NODE_IDS_OK=0
if has_phase backend; then
  run_step "deps: uv lock --check" step_deps_lock
  if step_passed; then
    run_step "deps: uv sync --locked --group dev" step_deps_sync
    if step_passed; then
      DEPS_OK=1
    fi
  fi
  if [ "$DEPS_OK" = 1 ]; then
    run_step "backend: native runtime bindings" step_native_bindings
    run_step "backend: static typing policy gate" step_typing
    run_step "backend: deterministic OpenAPI schema and diagnostics" step_openapi
    run_step "backend: missing migrations check" step_makemigrations
    run_step "backend: migrate fresh database" step_migrate
    run_step "backend: migration baseline preflight" step_migration_preflight
    run_step "backend: Django system checks" step_django_check
    run_step "backend: collect serial node IDs" step_collect_node_ids
    if step_passed; then NODE_IDS_OK=1; else NODE_IDS_OK=0; fi
    run_step "backend: test lane (parallel)" step_pytest_parallel
    if step_passed; then PARALLEL_OK=1; else PARALLEL_OK=0; fi
    run_step "backend: test lane (serial_only)" step_pytest_serial
    if step_passed; then SERIAL_OK=1; else SERIAL_OK=0; fi
    if [ "$PARALLEL_OK" = 1 ] && [ "$SERIAL_OK" = 1 ]; then
      run_step "backend: combine lane coverage" step_combine_coverage
      if step_passed; then
        COVERAGE_OK=1
      else
        COVERAGE_OK=0
      fi
      run_step "backend: xdist lane matrix gate" step_xdist_matrix
      if [ "$NODE_IDS_OK" = 1 ]; then
        run_step "backend: certify test run (no skips, manifest parity)" step_test_report
      else
        skip_step "backend: certify test run (no skips, manifest parity)" "node ID collection failed"
      fi
      if [ "$COVERAGE_OK" = 1 ]; then
        run_step "backend: global coverage ratchet" step_coverage_baseline
      else
        skip_step "backend: global coverage ratchet" "coverage combine failed"
      fi
    else
      skip_step "backend: combine lane coverage" "at least one test lane failed"
      skip_step "backend: xdist lane matrix gate" "at least one test lane failed"
      skip_step "backend: certify test run (no skips, manifest parity)" "at least one test lane failed"
      skip_step "backend: global coverage ratchet" "at least one test lane failed"
    fi
  else
    skip_step "backend: full backend verification" "dependency synchronization failed"
  fi
fi

if has_phase lint; then
  if [ "$DEPS_OK" = 1 ] || uv run --locked --no-sync python -c 'import django' >/dev/null 2>&1; then
    LINT_ENV_OK=1
  else
    LINT_ENV_OK=0
  fi
  if [ "$LINT_ENV_OK" = 1 ]; then
    run_step "lint: ruff check" step_ruff_check
    run_step "lint: ruff format --check" step_ruff_format_check
    run_step "lint: localization catalog and product language" step_localization
    run_step "lint: flake8 complexity baseline gate" step_flake8_baseline
    run_step "lint: local-import policy gate" step_local_imports
    run_step "lint: escape-hatch policy gate" step_escape_hatches
    run_step "lint: release image pinning policy" step_image_pins
    run_step "lint: architecture boundary gate" step_architecture
    run_step "lint: architecture issue-state refresh" step_architecture_issue_states
    run_step "lint: exception policy gate" step_exception_policy
    run_step "lint: authored template lint" step_template_lint
    run_step "lint: CSP inline-style policy" step_inline_styles
  else
    skip_step "lint: static gates" "development environment is not synchronized (run the backend phase first)"
  fi
fi

if has_phase docs; then
  if [ "$DEPS_OK" = 1 ] || uv run --locked --no-sync python -c 'import django' >/dev/null 2>&1; then
    run_step "docs: mkdocs build --strict" step_docs_build
  else
    skip_step "docs: mkdocs build --strict" "development environment is not synchronized"
  fi
fi

if has_phase frontend; then
  run_step "frontend: npm ci" step_frontend_install
  if step_passed; then
    run_step "frontend: unit tests" step_frontend_unit_tests
    run_step "frontend: build assets" step_frontend_build
    run_step "frontend: tsc --noEmit" step_frontend_typecheck
    run_step "frontend: eslint" step_frontend_eslint
    run_step "frontend: stylelint" step_frontend_stylelint
  else
    skip_step "frontend: unit tests" "npm ci failed"
    skip_step "frontend: build assets" "npm ci failed"
    skip_step "frontend: tsc --noEmit" "npm ci failed"
    skip_step "frontend: eslint" "npm ci failed"
    skip_step "frontend: stylelint" "npm ci failed"
  fi
fi

if has_phase security; then
  run_step "security: policy validation and contract tests" step_security_policy
  if step_passed; then
    run_step "security: install checksum-verified Trivy and Gitleaks" step_security_install
    if step_passed; then
      run_step "security: Trivy dependency scan and threshold gate" step_trivy_dependencies
      run_step "security: Gitleaks content allowlist" step_gitleaks_allowlist
      run_step "security: Gitleaks commit history scan" step_gitleaks_history
    else
      skip_step "security: Trivy dependency scan and threshold gate" "security tool installation failed"
      skip_step "security: Gitleaks content allowlist" "security tool installation failed"
      skip_step "security: Gitleaks commit history scan" "security tool installation failed"
    fi
  else
    skip_step "security: scans" "security policy validation failed"
  fi
fi

if has_phase docker; then
  if docker_available; then
    run_step "docker: client and compose versions" step_docker_versions
    run_step "docker: smoke helpers, syntax and YAML validation" step_docker_helpers
    run_step "docker: production image build" step_docker_image_build
    if step_passed; then
      run_step "docker: production compose smoke test" step_docker_smoke
    else
      skip_step "docker: production compose smoke test" "image build failed"
    fi
  else
    unavailable_step "docker: client and compose versions" "Docker daemon not reachable (no daemon or /var/run/docker.sock mounted)"
    unavailable_step "docker: smoke helpers, syntax and YAML validation" "Docker daemon not reachable"
    unavailable_step "docker: production image build" "Docker daemon not reachable"
    unavailable_step "docker: production compose smoke test" "Docker daemon not reachable"
  fi
fi

if has_phase pg16; then
  # Self-contained on a fresh checkout: the pg16 phase syncs the locked dev
  # dependencies itself when the environment is not synchronized yet (the
  # backend phase does the same in the `deps` steps when it runs first).
  PG16_DEPS_OK=0
  if [ "$DEPS_OK" = 1 ] || uv run --locked --no-sync python -c 'import django' >/dev/null 2>&1; then
    PG16_DEPS_OK=1
  else
    run_step "pg16: uv sync --locked --group dev" step_deps_sync
    if step_passed; then PG16_DEPS_OK=1; fi
  fi
  if [ "$PG16_DEPS_OK" = 1 ]; then
    run_step "pg16: migrate and migration baseline preflight" step_pg16_migrate
    run_step "pg16: server version and btree_gist extension" step_pg16_version
    run_step "pg16: reservation overlap constraint suite" step_pg16_reservation_tests
  else
    skip_step "pg16: migrate and migration baseline preflight" "locked dev dependencies could not be synchronized"
    skip_step "pg16: server version and btree_gist extension" "locked dev dependencies could not be synchronized"
    skip_step "pg16: reservation overlap constraint suite" "locked dev dependencies could not be synchronized"
  fi
fi

if has_phase qualification; then
  QUALIFICATION_DEPS_OK=0
  if [ "$DEPS_OK" = 1 ] || uv run --locked --no-sync python -c 'import django' >/dev/null 2>&1; then
    QUALIFICATION_DEPS_OK=1
  else
    run_step "qualification: uv sync --locked --group dev" step_deps_sync
    if step_passed; then QUALIFICATION_DEPS_OK=1; fi
  fi
  if [ "$QUALIFICATION_DEPS_OK" = 1 ]; then
    run_step "qualification: migration rehearsals" step_qualification_migrations
    run_step "qualification: full demo-seed qualification" step_qualification_seed
  else
    skip_step "qualification: migration rehearsals" "locked dev dependencies could not be synchronized"
    skip_step "qualification: full demo-seed qualification" "locked dev dependencies could not be synchronized"
  fi
fi

# Built after the optional qualification phase so its coverage data file is
# included exactly like the CI `coverage-gates` job combines the qualification
# artifact when the change set requires it.
if [ "$COVERAGE_OK" = 1 ]; then
  run_step "backend: combined coverage report (lanes and qualification)" step_combined_coverage
  if step_passed; then
    if [ -n "$BASE_REF" ]; then
      run_step "backend: differential coverage vs $BASE_REF" step_diff_coverage
    else
      skip_step "backend: differential coverage" "no --base-ref supplied (release tags have no change set)"
    fi
  else
    skip_step "backend: differential coverage" "combined coverage report failed"
  fi
elif has_phase backend; then
  if [ "$PARALLEL_OK" = 1 ] && [ "$SERIAL_OK" = 1 ]; then
    skip_step "backend: combined coverage report (lanes and qualification)" "coverage combine failed"
    skip_step "backend: differential coverage" "coverage combine failed"
  else
    skip_step "backend: combined coverage report (lanes and qualification)" "at least one test lane failed"
    skip_step "backend: differential coverage" "at least one test lane failed"
  fi
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

PASS_COUNT=$(awk -F'\t' '$1 == "PASS" {n++} END {print n+0}' "$SUMMARY_TSV")
FAIL_COUNT=$(awk -F'\t' '$1 == "FAIL" {n++} END {print n+0}' "$SUMMARY_TSV")
SKIPPED_COUNT=$(awk -F'\t' '$1 == "SKIPPED" {n++} END {print n+0}' "$SUMMARY_TSV")
UNAVAILABLE_COUNT=$(awk -F'\t' '$1 == "UNAVAILABLE" {n++} END {print n+0}' "$SUMMARY_TSV")

{
  printf '# Canonical verification summary\n\n'
  printf -- '- Repository: `%s`\n' "$REPO"
  printf -- '- HEAD: `%s` (`%s`)\n' "$(git -C "$REPO" rev-parse HEAD)" "$(git -C "$REPO" describe --tags --exact-match 2>/dev/null || echo no exact tag)"
  printf -- '- Phases: `%s`\n' "$PHASES"
  printf -- '- Result: %s passed, %s failed, %s skipped, %s unavailable\n\n' "$PASS_COUNT" "$FAIL_COUNT" "$SKIPPED_COUNT" "$UNAVAILABLE_COUNT"
  printf '| Status | Step | Seconds | Detail |\n|---|---|---|---|\n'
  while IFS=$'\t' read -r status name seconds log; do
    detail="$log"
    case "$status" in
      PASS|FAIL) detail="\`$(basename "$log")\`" ;;
    esac
    printf '| %s | %s | %s | %s |\n' "$status" "$name" "$seconds" "$detail"
  done <"$SUMMARY_TSV"
} >"$SUMMARY_MD"

echo
printf '=== canonical-verify summary: %s passed, %s failed, %s skipped, %s unavailable ===\n' \
  "$PASS_COUNT" "$FAIL_COUNT" "$SKIPPED_COUNT" "$UNAVAILABLE_COUNT"
while IFS=$'\t' read -r status name seconds log; do
  printf '%-11s %-52s %4ss  %s\n' "$status" "$name" "$seconds" "$log"
done <"$SUMMARY_TSV"
echo
printf 'summary: %s\n' "$SUMMARY_MD"

if [ "$FAIL_COUNT" -gt 0 ]; then
  exit 1
fi
exit 0

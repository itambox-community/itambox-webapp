#!/usr/bin/env bash
# Multi-version 1.x upgrade qualification runner.
#
# Restores deterministic sanitized SQL fixtures of published 1.x schema
# generations, validates every invariant from the upgrade-flow design against
# the candidate checkout, and exercises the fail-closed negative paths.
#
# Environment:
#   ITAMBOX_QUALIFICATION_ANCHORS        space/comma separated fixture anchors
#                                        (default: v1.0.0 v1.0.2 v1.2.0 v1.3.1)
#   ITAMBOX_QUALIFICATION_NEGATIVE_CASES 1 to run the fail-closed cases (default 1)
#   ITAMBOX_QUALIFICATION_EVIDENCE       evidence root (default: ${TMPDIR:-/tmp}/itambox-upgrade-qualification)
#   ITAMBOX_QUALIFICATION_REPO           candidate checkout (default: this repository)
#   ITAMBOX_QUALIFICATION_FIXTURES       fixture directory (default: scripts/qualification/fixtures)
#   ITAMBOX_QUALIFICATION_PYTHON         Python executable for candidate commands
#                                        (default: uv run --locked --group dev python)
#   ITAMBOX_QUALIFICATION_PSQL           psql command (default: psql)
#   ITAMBOX_QUALIFICATION_CREATEDB       createdb command (default: createdb)
#   ITAMBOX_QUALIFICATION_DROPDB         dropdb command (default: dropdb)
#   ITAMBOX_DB_* / PG*                   database connection inherited by the app and client tools
set -Eeuo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
qualification_root="$(cd "$here/.." && pwd)"
helpers="$qualification_root/upgrade_qualification"
repo="${ITAMBOX_QUALIFICATION_REPO:-$(git -C "$here" rev-parse --show-toplevel)}"
fixtures_dir="${ITAMBOX_QUALIFICATION_FIXTURES:-$qualification_root/fixtures}"
baseline_manifest="$repo/itambox/core/migration_baseline_manifest.json"

anchors_raw="${ITAMBOX_QUALIFICATION_ANCHORS:-v1.0.0 v1.0.2 v1.2.0 v1.3.1}"
read -r -a anchors <<< "${anchors_raw//,/ }"
negative_cases="${ITAMBOX_QUALIFICATION_NEGATIVE_CASES:-1}"

if [ -n "${ITAMBOX_QUALIFICATION_PYTHON:-}" ]; then
  py=("$ITAMBOX_QUALIFICATION_PYTHON")
else
  py=(uv run --locked --group dev python)
fi
psql_cmd=(${ITAMBOX_QUALIFICATION_PSQL:-psql})
createdb_cmd=(${ITAMBOX_QUALIFICATION_CREATEDB:-createdb})
dropdb_cmd=(${ITAMBOX_QUALIFICATION_DROPDB:-dropdb})

run_id="$(date -u +%Y%m%d%H%M%S)-$$"
evidence="${ITAMBOX_QUALIFICATION_EVIDENCE:-${TMPDIR:-/tmp}/itambox-upgrade-qualification}/upgrade-$run_id"
mkdir -p "$evidence/logs" "$evidence/media"
evidence="$(cd "$evidence" && pwd)"
logs="$evidence/logs"
export ITAMBOX_MEDIA_ROOT="$evidence/media"

created_dbs=()
cleanup() {
  local rc=$?
  for db in "${created_dbs[@]}"; do
    "${dropdb_cmd[@]}" --if-exists "$db" >/dev/null 2>&1 || true
  done
  printf 'run_id=%s\nexit_code=%s\n' "$run_id" "$rc" > "$evidence/cleanup.txt"
  exit "$rc"
}
trap cleanup EXIT

run_python() {
  (cd "$repo" && "${py[@]}" "$@")
}
run_python_db() {
  local db=$1
  shift
  (cd "$repo" && ITAMBOX_DB_NAME="$db" "${py[@]}" "$@")
}
run_manage() {
  local db=$1 label=$2
  shift 2
  local rc
  set +e
  (cd "$repo/itambox" && ITAMBOX_ENV=dev ITAMBOX_DB_NAME="$db" "${py[@]}" manage.py "$@") \
    > "$logs/$label.stdout" 2> "$logs/$label.stderr"
  rc=$?
  set -e
  printf '%s' "$rc" > "$logs/$label.rc"
  printf '%-58s rc=%s\n' "$label" "$rc"
}
assert_rc() {
  local label=$1 expected=$2 rc
  rc="$(cat "$logs/$label.rc")"
  if [ "$rc" != "$expected" ]; then
    echo "FAIL: $label expected rc=$expected got rc=$rc" >&2
    tail -n 30 "$logs/$label.stderr" >&2 || true
    tail -n 20 "$logs/$label.stdout" >&2 || true
    exit 1
  fi
}
assert_stdout_contains() {
  local label=$1 pattern=$2
  if ! grep -Fq -- "$pattern" "$logs/$label.stdout"; then
    echo "FAIL: $label stdout does not contain: $pattern" >&2
    tail -n 30 "$logs/$label.stdout" >&2 || true
    tail -n 30 "$logs/$label.stderr" >&2 || true
    exit 1
  fi
}
assert_not_stdout_contains() {
  local label=$1 pattern=$2
  if grep -Fq -- "$pattern" "$logs/$label.stdout"; then
    echo "FAIL: $label stdout unexpectedly contains: $pattern" >&2
    tail -n 30 "$logs/$label.stdout" >&2 || true
    exit 1
  fi
}
new_db() {
  local db=$1
  created_dbs+=("$db")
  "${createdb_cmd[@]}" "$db" >/dev/null
}
restore_fixture() {
  local fixture=$1 db=$2
  new_db "$db"
  gzip -dc "$fixture" | "${psql_cmd[@]}" -X -q -v ON_ERROR_STOP=1 -d "$db" >/dev/null
}
capture_recorder() {
  local db=$1 file=$2
  "${psql_cmd[@]}" -X -t -A -d "$db" \
    -c "SELECT app || '.' || name FROM django_migrations ORDER BY 1" > "$file"
}

echo "== prerequisites =="
for tool in git python3 gzip timeout; do
  command -v "$tool" >/dev/null || { echo "$tool is required" >&2; exit 2; }
done
if [ -z "${ITAMBOX_QUALIFICATION_PYTHON:-}" ]; then
  command -v uv >/dev/null || { echo "uv is required without ITAMBOX_QUALIFICATION_PYTHON" >&2; exit 2; }
fi
command -v "${psql_cmd[0]}" >/dev/null || { echo "${psql_cmd[0]} is required" >&2; exit 2; }
command -v "${createdb_cmd[0]}" >/dev/null || { echo "${createdb_cmd[0]} is required" >&2; exit 2; }
command -v "${dropdb_cmd[0]}" >/dev/null || { echo "${dropdb_cmd[0]} is required" >&2; exit 2; }

run_python "$helpers/fixture_manifest.py" check --fixture-dir "$fixtures_dir"
run_python "$helpers/canary_env.py" --output "$evidence/canary.env" --media-root "$evidence/media"
set -a
# shellcheck disable=SC1091
. "$evidence/canary.env"
set +a

candidate_revision="$(git -C "$repo" rev-parse HEAD)"
git -C "$repo" status --porcelain > "$evidence/candidate-status.txt"
printf '%s\n' "$candidate_revision" > "$evidence/candidate-revision.txt"
echo "candidate=$candidate_revision anchors=${anchors[*]}"

# ---------------------------------------------------------------------------
# Fresh HEAD reference database
# ---------------------------------------------------------------------------
fresh_db="itambox_upgrade_fresh_$run_id"
new_db "$fresh_db"
echo
echo "== fresh HEAD reference =="
run_manage "$fresh_db" fresh-startup startup_migrate --mode=apply
assert_rc fresh-startup 0
assert_stdout_contains fresh-startup "FRESH DATABASE DETECTED"
run_manage "$fresh_db" fresh-postflight migration_baseline_preflight --mode=postflight --format=json
assert_rc fresh-postflight 0
run_python "$helpers/assert_preflight.py" "$logs/fresh-postflight.stdout" --state current --exit-code 0 --mode postflight
run_manage "$fresh_db" fresh-schema capture_schema_evidence
assert_rc fresh-schema 0
cp "$logs/fresh-schema.stdout" "$evidence/fresh-schema.json"
capture_recorder "$fresh_db" "$evidence/fresh-recorder.txt"

# ---------------------------------------------------------------------------
# Positive matrix: every selected published fixture anchor
# ---------------------------------------------------------------------------
passed_anchors=()
for anchor in "${anchors[@]}"; do
  fixture_file="$fixtures_dir/$anchor.sql.gz"
  generation="$(run_python "$helpers/fixture_manifest.py" get "$anchor" generation --fixture-dir "$fixtures_dir")"
  release_revision="$(run_python "$helpers/fixture_manifest.py" get "$anchor" revision --fixture-dir "$fixtures_dir")"
  if [ -z "$generation" ]; then
    echo "FAIL: fixture manifest has no generation for anchor $anchor" >&2
    exit 1
  fi
  db="itambox_upgrade_${anchor//[.-]/_}_$run_id"

  echo
  echo "== $anchor -> HEAD (generation $generation) =="
  restore_fixture "$fixture_file" "$db"

  # 1. Preflight before upgrade: upgrade-ready with the expected origin.
  run_manage "$db" "$anchor-preflight-before" migration_baseline_preflight --format=json
  assert_rc "$anchor-preflight-before" 0
  run_python "$helpers/assert_preflight.py" "$logs/$anchor-preflight-before.stdout" \
    --state upgrade-ready --exit-code 0 --origin "$generation" --mode upgrade

  # 2. Upgrade through startup_migrate --mode=apply (advisory lock).
  run_manage "$db" "$anchor-upgrade" startup_migrate --mode=apply
  assert_rc "$anchor-upgrade" 0
  assert_stdout_contains "$anchor-upgrade" "upgrade-ready from schema generation $generation"
  assert_stdout_contains "$anchor-upgrade" "schema is current and no migrations are pending"

  # 3. Idempotence: second call recognizes current and applies nothing.
  run_manage "$db" "$anchor-idempotent" startup_migrate --mode=apply
  assert_rc "$anchor-idempotent" 0
  assert_stdout_contains "$anchor-idempotent" "schema is current; skipping migrate"
  assert_not_stdout_contains "$anchor-idempotent" "Applying "

  # 4. Postflight, deploy check and model drift check.
  run_manage "$db" "$anchor-postflight" migration_baseline_preflight --mode=postflight --format=json
  assert_rc "$anchor-postflight" 0
  run_python "$helpers/assert_preflight.py" "$logs/$anchor-postflight.stdout" \
    --state current --exit-code 0 --mode postflight
  run_manage "$db" "$anchor-check-deploy" check --deploy
  assert_rc "$anchor-check-deploy" 0
  run_manage "$db" "$anchor-makemigrations" makemigrations --check --dry-run
  assert_rc "$anchor-makemigrations" 0
  assert_stdout_contains "$anchor-makemigrations" "No changes detected"

  # 5. Semantic schema parity and identical migration recorder.
  run_manage "$db" "$anchor-schema" capture_schema_evidence
  assert_rc "$anchor-schema" 0
  if ! cmp -s "$evidence/fresh-schema.json" "$logs/$anchor-schema.stdout"; then
    echo "FAIL: $anchor schema evidence is not byte-identical to the fresh HEAD database" >&2
    diff -u "$evidence/fresh-schema.json" "$logs/$anchor-schema.stdout" | head -40 >&2 || true
    exit 1
  fi
  run_python "$helpers/compare_schema_evidence.py" "$evidence/fresh-schema.json" "$logs/$anchor-schema.stdout" "$anchor"
  capture_recorder "$db" "$evidence/$anchor-recorder.txt"
  if ! diff -u "$evidence/fresh-recorder.txt" "$evidence/$anchor-recorder.txt" > "$logs/$anchor-recorder.diff"; then
    echo "FAIL: $anchor migration recorder differs from the fresh install" >&2
    head -40 "$logs/$anchor-recorder.diff" >&2 || true
    exit 1
  fi
  echo "  $anchor schema evidence and migration recorder identical to the fresh install"

  # 6. Data, crypto, token, isolation and guard canaries.
  run_manage "$db" "$anchor-verify" shell -c "import sys; sys.path.insert(0, '$helpers'); import verify_upgrade"
  assert_rc "$anchor-verify" 0
  assert_stdout_contains "$anchor-verify" "VERIFY "
  run_manage "$db" "$anchor-recovery" capture_recovery_evidence \
    --revision "$candidate_revision" \
    --license-pk 9001 --email-settings-pk 1 --webhook-pk 9001 --attachment-pk 9001
  assert_rc "$anchor-recovery" 0
  run_python "$helpers/verify_recovery_evidence.py" "$logs/$anchor-recovery.stdout"

  # 7. Runtime smoke: health, login + asset list, and worker startup.
  run_manage "$db" "$anchor-runtime-smoke" shell -c "import sys; sys.path.insert(0, '$helpers'); import runtime_smoke"
  assert_rc "$anchor-runtime-smoke" 0
  assert_stdout_contains "$anchor-runtime-smoke" "RUNTIME_SMOKE "
  set +e
  (cd "$repo/itambox" && ITAMBOX_ENV=dev ITAMBOX_DB_NAME="$db" timeout 12s "${py[@]}" manage.py qcluster) \
    > "$logs/$anchor-worker.log" 2>&1
  worker_rc=$?
  set -e
  if [ "$worker_rc" -ne 0 ] && [ "$worker_rc" -ne 124 ]; then
    echo "FAIL: qcluster exited unexpectedly with rc=$worker_rc" >&2
    tail -n 30 "$logs/$anchor-worker.log" >&2 || true
    exit 1
  fi
  if grep -qi "traceback" "$logs/$anchor-worker.log"; then
    echo "FAIL: qcluster logged a traceback" >&2
    tail -n 40 "$logs/$anchor-worker.log" >&2 || true
    exit 1
  fi
  if ! grep -Fq "Q Cluster" "$logs/$anchor-worker.log"; then
    echo "FAIL: qcluster did not start" >&2
    tail -n 40 "$logs/$anchor-worker.log" >&2 || true
    exit 1
  fi
  passed_anchors+=("$anchor")
  echo "  $anchor PASS"
done

# ---------------------------------------------------------------------------
# Negative cases (fail-closed): one restore per case so they stay independent.
# ---------------------------------------------------------------------------
passed_negatives=()
if [ "$negative_cases" = "1" ]; then
  negative_fixture="$fixtures_dir/v1.0.0.sql.gz"
  if [ ! -f "$negative_fixture" ]; then
    echo "FAIL: negative cases require the v1.0.0 fixture" >&2
    exit 1
  fi

  run_negative_preflight() {
    local case=$1 expected_state=$2 db=$3
    run_manage "$db" "negative-$case-preflight" migration_baseline_preflight --format=json
    assert_rc "negative-$case-preflight" 1
    run_python "$helpers/assert_preflight.py" "$logs/negative-$case-preflight.stdout" \
      --state "$expected_state" --exit-code 1 --mode upgrade
    run_manage "$db" "negative-$case-apply" startup_migrate --mode=apply
    assert_rc "negative-$case-apply" 1
    if ! grep -Fq "$expected_state" "$logs/negative-$case-apply.stdout" "$logs/negative-$case-apply.stderr"; then
      echo "FAIL: negative $case did not report $expected_state" >&2
      cat "$logs/negative-$case-apply.stdout" "$logs/negative-$case-apply.stderr" >&2 || true
      exit 1
    fi
    passed_negatives+=("$case")
    echo "  negative $case PASS ($expected_state)"
  }

  echo
  echo "== negative cases (fail-closed) =="
  for case in pre-1-0-beta4 pre-1-0-beta5 interrupted recorder-missing; do
    db="itambox_upgrade_neg_${case//-/_}_$run_id"
    restore_fixture "$negative_fixture" "$db"
    run_python_db "$db" "$helpers/mutate_recorder.py" "$case" --manifest "$baseline_manifest" >/dev/null
    case "$case" in
      pre-1-0-beta4|pre-1-0-beta5) expected="unsupported-pre-1-0-state" ;;
      interrupted) expected="interrupted-or-unreleased-state" ;;
      recorder-missing) expected="recorder-missing-on-populated-db" ;;
    esac
    run_negative_preflight "$case" "$expected" "$db"
  done

  # ITAMBOX_AUTO_MIGRATE=False on an unmigrated database must fail closed
  # through the real container entrypoint routing.
  db="itambox_upgrade_neg_auto_migrate_$run_id"
  restore_fixture "$negative_fixture" "$db"
  tool_bin="$evidence/tool-bin"
  mkdir -p "$tool_bin"
  {
    printf '#!/bin/sh\nexec '
    printf '%q ' "${py[@]}"
    printf '"$@"\n'
  } > "$tool_bin/python"
  chmod +x "$tool_bin/python"
  set +e
  (cd "$repo/itambox" && ITAMBOX_ENV=dev ITAMBOX_DB_NAME="$db" ITAMBOX_AUTO_MIGRATE=False \
    PATH="$tool_bin:$PATH" sh "$repo/docker/entrypoint.sh" web) \
    > "$logs/negative-auto-migrate.log" 2>&1
  auto_rc=$?
  set -e
  if [ "$auto_rc" -ne 1 ]; then
    echo "FAIL: ITAMBOX_AUTO_MIGRATE=False on an unmigrated database exited rc=$auto_rc" >&2
    tail -n 40 "$logs/negative-auto-migrate.log" >&2 || true
    exit 1
  fi
  if ! grep -Fq "schema is not ready" "$logs/negative-auto-migrate.log"; then
    echo "FAIL: entrypoint verify guard did not report schema is not ready" >&2
    tail -n 40 "$logs/negative-auto-migrate.log" >&2 || true
    exit 1
  fi
  if grep -Fq "Starting gunicorn" "$logs/negative-auto-migrate.log"; then
    echo "FAIL: gunicorn started despite the fail-closed verify guard" >&2
    exit 1
  fi
  passed_negatives+=("auto-migrate-disabled")
  echo "  negative auto-migrate-disabled PASS (schema is not ready)"
fi

python3 - "$evidence/result.json" "$run_id" "$candidate_revision" "${passed_anchors[@]}" -- "${passed_negatives[@]}" <<'PY'
import json
import sys

path, run_id, revision = sys.argv[1:4]
rest = sys.argv[4:]
separator = rest.index("--") if "--" in rest else len(rest)
anchors = rest[:separator]
negatives = rest[separator + 1 :] if separator < len(rest) else []
with open(path, "w", encoding="utf-8") as handle:
    json.dump(
        {
            "run_id": run_id,
            "candidate_revision": revision,
            "anchors": anchors,
            "negative_cases": negatives,
            "result": "UPGRADE_QUALIFICATION_PASS",
        },
        handle,
        indent=2,
        sort_keys=True,
    )
    handle.write("\n")
PY

echo
echo "UPGRADE_QUALIFICATION_PASS evidence=$evidence anchors=${passed_anchors[*]} negatives=${passed_negatives[*]}"

#!/bin/sh
# ITAMbox container entrypoint: fail-closed startup migration routing.
#
#   web (default CMD) / gunicorn ...  -> startup guard, then exec gunicorn
#   migrate                           -> apply pending migrations and exit
#   worker / python manage.py qcluster -> wait for schema readiness, then qcluster
#   anything else                     -> exec "$@" unchanged (no database access)
set -eu

run_web_guard() {
    case "$(printf '%s' "${ITAMBOX_AUTO_MIGRATE-true}" | tr '[:upper:]' '[:lower:]')" in
        true|1|t|yes|y|on)
            python manage.py startup_migrate --mode=apply
            ;;
        *)
            python manage.py startup_migrate --mode=verify
            ;;
    esac
}

exec_default_web() {
    run_web_guard
    exec gunicorn core.wsgi:application \
        --bind 0.0.0.0:8000 \
        --workers "${WEB_CONCURRENCY:-3}" \
        --timeout 120 \
        --max-requests "${GUNICORN_MAX_REQUESTS:-1000}" \
        --max-requests-jitter "${GUNICORN_MAX_REQUESTS_JITTER:-100}"
}

if [ "$#" -eq 0 ]; then
    set -- web
fi

case "$1" in
    web)
        exec_default_web
        ;;
    gunicorn|*/gunicorn)
        run_web_guard
        exec "$@"
        ;;
    migrate)
        exec python manage.py startup_migrate --mode=apply
        ;;
    worker)
        python manage.py startup_migrate --mode=wait
        exec python manage.py qcluster
        ;;
    python|python3|*/python|*/python3)
        if [ "${2:-}" = "manage.py" ] && [ "${3:-}" = "qcluster" ]; then
            "$1" manage.py startup_migrate --mode=wait
        fi
        exec "$@"
        ;;
    *)
        exec "$@"
        ;;
esac

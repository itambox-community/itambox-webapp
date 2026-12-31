# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

# ---- Stage 1: build the frontend (SCSS + vendor copy + JS bundle) ----
# Keep the readable tag beside the authoritative multi-arch index digest; Dependabot maintains these pins.
FROM node:26-slim@sha256:e6bedef217677b276c591795e169840edd9096dbf13f29df8ef8d1856b8820bc AS frontend
WORKDIR /app
COPY itambox/package.json itambox/package-lock.json ./
RUN npm ci
# Only the frontend build inputs: Python and template edits must not bust this
# stage's layer cache.
COPY itambox/bundle.mjs itambox/copy-vendor.mjs itambox/postcss.config.js itambox/tsconfig.json ./
COPY itambox/static/src/ ./static/src/
RUN npm run build:all


# ---- Stage 2: resolve the exact production Python environment ----
FROM python:3.12-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e AS python-deps

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        gcc libldap2-dev libpq-dev libsasl2-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project


# ---- Stage 3: build documentation from its locked dependency group ----
FROM python:3.12-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e AS docs

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY --from=uv /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --only-group docs --no-install-project
COPY itambox/mkdocs.yml ./itambox/mkdocs.yml
COPY itambox/docs/ ./itambox/docs/
WORKDIR /app/itambox
RUN /app/.venv/bin/mkdocs build --strict


# ---- Stage 4: minimal runtime image ----
FROM python:3.12-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e

ARG ITAMBOX_VERSION=dev
ARG ITAMBOX_REVISION=unknown
ARG ITAMBOX_SOURCE=https://github.com/itambox-community/itambox-webapp

LABEL org.opencontainers.image.title="ITAMbox" \
      org.opencontainers.image.description="Open-source IT asset management" \
      org.opencontainers.image.version="${ITAMBOX_VERSION}" \
      org.opencontainers.image.revision="${ITAMBOX_REVISION}" \
      org.opencontainers.image.source="${ITAMBOX_SOURCE}"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ITAMBOX_ENV=prod \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# Create the unprivileged user before any application file lands, so every COPY
# below can set ownership directly instead of a recursive chown layer that
# duplicates /app in the overlay filesystem.
RUN useradd --system --uid 1001 --create-home appuser \
    && chown appuser:appuser /app

# Runtime tools and libraries for PostgreSQL, LDAP, SAML/xmlsec, and libmagic.
# openssl, libssl3, tzdata, libpcre2-8-0 and apt are named explicitly so this
# install upgrades them to the current bookworm-security builds; the slim base
# image ships the builds from its own build time, and a plain install would
# leave them in place. The same applies to the base OS runtime libraries below
# (util-linux, glibc, PAM, shadow account tools, zstd, zlib): naming them upgrades
# the copies the base image was built with instead of inheriting stale security
# fixes.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        apt ca-certificates openssl libssl3 postgresql-client libpq5 libldap-2.5-0 libsasl2-2 xmlsec1 tzdata libmagic1 libpcre2-8-0 \
        util-linux bsdutils libblkid1 libmount1 libsmartcols1 libuuid1 \
        passwd login \
        libc6 libc-bin libpam0g libpam-modules libpam-modules-bin libpam-runtime \
        libzstd1 zlib1g \
    && rm -rf /var/lib/apt/lists/*

# collectstatic, gunicorn, qcluster, and the health check all run from the locked
# /app/.venv and never install packages. Remove the unused global pip package and
# its ensurepip bootstrap wheel from the final image only.
RUN set -eu; \
    test -x /usr/local/bin/python3.12; \
    if /usr/local/bin/python3.12 -c "import pip" 2>/dev/null; then \
        /usr/local/bin/python3.12 -m pip uninstall --yes pip; \
    fi; \
    rm -rf /usr/local/lib/python3.12/ensurepip

COPY --from=python-deps --chown=appuser:appuser /app/.venv /app/.venv
# Frontend sources, JS build config, documentation sources and test suites are
# build-time inputs only (the frontend and docs stages consume them); they never
# ship in the runtime image. Built assets arrive from the stages below.
COPY --chown=appuser:appuser \
    --exclude=tests \
    --exclude=conftest.py \
    --exclude=docs \
    --exclude=mkdocs.yml \
    --exclude=static/src \
    --exclude=package.json \
    --exclude=package-lock.json \
    --exclude=bundle.mjs \
    --exclude=copy-vendor.mjs \
    --exclude=postcss.config.js \
    --exclude=tsconfig.json \
    --exclude=eslint.config.js \
    itambox/ .
# License and attribution notices ship with the distributed application so the
# bundled third-party components (Apache ECharts, zrender, d3-derived parts,
# and the vendored frontend set copied into static/dist/vendor/) stay
# attributed in every runtime image.
COPY --chown=appuser:appuser NOTICE LICENSE THIRD-PARTY-NOTICES.md ./
COPY --chown=appuser:appuser LICENSES/ ./LICENSES/
# Container entrypoint (0755 enforced at COPY time so Windows checkouts keep
# the executable bit): routes web/migrate/worker starts through the fail-closed
# startup migration guard before handing over PID 1 with exec.
COPY --chmod=0755 --chown=appuser:appuser docker/entrypoint.sh /app/entrypoint.sh
COPY --from=frontend --chown=appuser:appuser /app/static/dist ./static/dist
COPY --from=docs --chown=appuser:appuser /app/itambox/static/docs ./static/docs

# Verify the complete runtime filesystem, including the copied venv, cannot
# import or invoke pip before any application command runs.
RUN set -eu; \
    test -x /usr/local/bin/python3.12; \
    test -x /app/.venv/bin/python; \
    if /usr/local/bin/python3.12 -c "import pip" 2>/dev/null; then \
        echo "global pip module survived runtime-image hardening" >&2; \
        exit 1; \
    fi; \
    if /usr/local/bin/python3.12 -c "import ensurepip" 2>/dev/null; then \
        echo "ensurepip survived runtime-image hardening" >&2; \
        exit 1; \
    fi; \
    if /app/.venv/bin/python -c "import pip" 2>/dev/null; then \
        echo "runtime venv contains pip" >&2; \
        exit 1; \
    fi; \
    for pip_path in /app/.venv/bin/pip /app/.venv/bin/pip3 /app/.venv/bin/pip3.12; do \
        if [ -e "$pip_path" ]; then \
            echo "runtime venv contains pip entry point: $pip_path" >&2; \
            exit 1; \
        fi; \
    done; \
    for pip_command in pip pip3 pip3.12; do \
        if command -v "$pip_command" >/dev/null 2>&1; then \
            echo "runtime PATH exposes pip entry point: $pip_command" >&2; \
            exit 1; \
        fi; \
    done

# Everything below runs unprivileged: files it writes (staticfiles, bytecode)
# are already owned by appuser, so no ownership fix-up layer is needed.
USER appuser

# Collect static assets at build time. No database access is required, but prod
# settings reject missing secrets, so generate throwaway build-only values per
# build: a source-known literal would be readable via `docker history` AND would
# satisfy the structural contract, which must never legitimize a published key.
# These values never enter the runtime environment (RUN-scope only).
RUN ITAMBOX_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
    ITAMBOX_DB_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" \
    python manage.py collectstatic --noinput

# Ship bytecode for the application code. PYTHONDONTWRITEBYTECODE stays set, so
# nothing is written at runtime (and the unprivileged user could not anyway);
# without this a fresh worker compiles every module on first import. The venv is
# already compiled by uv (UV_COMPILE_BYTECODE) and is skipped here.
RUN python -m compileall -q -x '/(\.venv|node_modules|static)/' /app

EXPOSE 8000

# Same probe as the compose `app` service, so a plain `docker run` is monitored too.
# The longer start period covers standalone auto-migrate startups behind the
# PostgreSQL advisory lock before gunicorn binds port 8000.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=5 \
    CMD ["python", "-c", "import urllib.request as u,sys; req=u.Request('http://127.0.0.1:8000/health/', headers={'Host':'127.0.0.1','X-Forwarded-Proto':'https'}); sys.exit(0 if u.urlopen(req, timeout=5).status==200 else 1)"]

# Container entrypoint: the default `web` command runs the startup migration
# guard (ITAMBOX_AUTO_MIGRATE defaults to True in the image) and then execs
# gunicorn as PID 1. `migrate` applies migrations once; `worker` waits for
# schema readiness and execs `python manage.py qcluster`; every other command
# passes through untouched. WEB_CONCURRENCY, GUNICORN_MAX_REQUESTS and
# GUNICORN_MAX_REQUESTS_JITTER tune gunicorn at runtime; workers are recycled
# after ~1000 requests (+ up to 100 jitter) to bound memory growth.
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["web"]

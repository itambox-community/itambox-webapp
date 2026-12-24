# Canonical verification environment

The blocking CI workflows define what "verified" means for this repository.
This document defines the reproducible environment that runs the same checks
outside GitHub Actions, on Linux, with enough memory for the complete backend
suite and the coverage certification.

An ad-hoc workspace is not that environment. The two pytest lanes
(`-n auto --dist=loadscope -m 'not serial_only'` and `-m serial_only`) with
branch coverage create and migrate a fresh test database and fan out to one
worker per CPU; a 2.5 GiB cgroup limit kills them with SIGKILL during database
creation and leaves no coverage report at all. Use the stack below instead.

## Pinned toolchain

The verification image and stack mirror the toolchain the workflows at v1.3.0
assume on `ubuntu-latest`. Every version is pinned in the files named in the
last column; base images carry a tag and a SHA-256 digest.

| Component | Version | Defined in |
|---|---|---|
| Base OS | Ubuntu 24.04, pinned by digest | `.devcontainer/Dockerfile` |
| Python | 3.12 (`>=3.12,<3.13`) | `pyproject.toml`, `.python-version` |
| uv | 0.14.0 (`required-version`) | `pyproject.toml`, `.devcontainer/Dockerfile` |
| Node.js / npm | 26.15.1 / 11.21.3 (Node 26 line) | `.devcontainer/Dockerfile` |
| PostgreSQL (primary) | 18, `postgres:18@sha256:74935e72…` | `docker-compose.verify.yml` (same digest as `ci.yml`) |
| PostgreSQL (compatibility) | 16, `postgres:16@sha256:1a6ab3f5…` | `docker-compose.verify.yml` `pg16` profile (same digest as `runner-validation.yml`) |
| Docker CLI / Compose | 29.10.2 / 5.8.1 | `.devcontainer/Dockerfile` |
| Native build deps | gcc, libldap2-dev, libsasl2-dev, libssl-dev, libpq-dev, libmagic1, xmlsec1 | `.devcontainer/Dockerfile` (same list `ci.yml` installs) |
| Python dependencies | exact lock, `uv sync --locked --group dev` | `uv.lock` |
| Frontend dependencies | exact lock, `npm ci` | `itambox/package-lock.json` |

## Resource limits

| Container | Default limit | Override | Notes |
|---|---|---|---|
| `verify` | 8 GiB | `ITAMBOX_VERIFY_MEMORY` | The default matches what the parallel lane needs with `-n auto` on 4 CPUs: the four xdist workers each import Django and measure branch coverage, and a 4 GiB limit OOM-kills workers mid-run. |
| `postgres` / `postgres16` | 1 GiB | `ITAMBOX_DB_MEMORY` | One disposable cluster per run; the suite creates and drops its own test databases. |

The verification container needs 4 CPUs in practice (`pytest -n auto` spawns
one worker per visible CPU) and 8 GiB with the default `-n auto`. On a host that
cannot give the container 8 GiB, use the measured floor instead: a 4.5 GiB
limit with a reduced worker count. `PYTEST_WORKERS=2` runs the identical test
partition (same `-m` selection, same `--dist=loadscope` scheduling) with roughly
half the worker memory, and `PYTEST_WORKERS=1` runs that same partition in a
single worker when memory or runtime trade-offs call for the smallest footprint:

```bash
ITAMBOX_VERIFY_MEMORY=4500m PYTEST_WORKERS=2 \
  docker compose -f docker-compose.verify.yml run --rm verify
```

Measured on a 4 vCPU / 5.9 GiB host against v1.3.0 (see the verification
record for logs): 4 GiB with `-n auto` (4 workers) OOM-kills workers mid-run,
4.5 GiB with `-n 3` OOM-kills all three, and 4.5 GiB with `PYTEST_WORKERS=2`
runs both lanes to completion with no cgroup OOM (`oom_kill 0`, peak about
3.85 GiB including PostgreSQL).

The run also needs roughly 4 GiB of free disk for the image, the Python virtual
environment, `node_modules` and the production image the Docker checks build.

## Provisioning

### Docker Compose stack (recommended)

From the repository root, on a Linux host with Docker, 4 CPUs and at least
8 GiB of available memory:

```bash
docker compose -f docker-compose.verify.yml build
docker compose -f docker-compose.verify.yml run --rm verify
docker compose -f docker-compose.verify.yml down -v
```

On a host that cannot give the container 8 GiB, use the measured floor from
"Resource limits": `ITAMBOX_VERIFY_MEMORY=4500m PYTEST_WORKERS=2 docker compose
-f docker-compose.verify.yml run --rm verify`.

The stack starts PostgreSQL 18 with the same credentials and database name the
CI test job uses (`itambox_ci`), mounts the checkout at `/workspace`, and runs
`scripts/canonical-verify.sh`. `docker compose … down -v` removes the
container-local cluster afterwards. The whole flow works from a fresh checkout
without prior local setup: the runner syncs the locked dev dependencies inside
the verification container.

`GH_TOKEN` is optional. When it is set in the host environment, Compose passes
it read-only into the verification container for the
`lint: architecture issue-state refresh` step, which uses the `gh` CLI to read
the tracking issues referenced by `scripts/architecture_baseline.json`. Without
it that one step records `UNAVAILABLE` and the rest of the run is unaffected.
The token is an environment variable only: the runner never prints it and it
must never be written into a file, committed, or passed on a command line.

The Docker socket is bind-mounted with `create_host_path: false`, so a missing
`/var/run/docker.sock` on the host fails the mount loudly instead of creating a
directory at that path. On a host without a Docker daemon, run the stack
without the socket mount (or omit the `docker` phase) and read the Docker rows
as unavailable.

The PostgreSQL 16 compatibility lane runs separately and explicitly:

```bash
docker compose -f docker-compose.verify.yml --profile pg16 run --rm pg16-check
```

The `pg16` phase is self-contained on a fresh checkout: it synchronizes the
locked dev dependencies when `.venv` is not present yet, then migrates a fresh
database and runs the version, `btree_gist` and reservation overlap checks. The
compose profile provides the PostgreSQL 16 target on `postgres16:5432`
(`ITAMBOX_DB_NAME=itambox_compat`); a direct invocation needs `ITAMBOX_DB_*`
pointing at a reachable PostgreSQL 16 database.

### Dev container

`.devcontainer/devcontainer.json` uses the same Compose stack and `verify`
service with `"overrideCommand": true`, so "Reopen in Container" keeps the
container alive with the devcontainer keep-alive command instead of executing
the runner entrypoint once and exiting. `postCreateCommand` synchronizes the
locked Python environment (`uv lock --check && uv sync --locked --group dev`).
Docker-dependent checks inside the dev container use the host daemon through the
mounted `/var/run/docker.sock`. Run the full verification from the dev container
terminal with `./scripts/canonical-verify.sh` or through `docker compose -f
docker-compose.verify.yml run --rm verify` on the host.

### Direct invocation

On a Linux host that already has Python 3.12, uv 0.14.0, Node.js 26 and a
reachable PostgreSQL 18 through `ITAMBOX_DB_*`:

```bash
scripts/canonical-verify.sh --repo . --artifacts artifacts/canonical
```

`scripts/canonical-verify.sh --help` lists the options. Useful variants:

```bash
# Only the backend gates and both test lanes
scripts/canonical-verify.sh --phases backend

# Differential coverage gate against a base ref (pull requests only)
scripts/canonical-verify.sh --phases backend --base-ref origin/main

# Migration rehearsals and the full demo-seed qualification (CI runs these
# only when the change set requires them)
scripts/canonical-verify.sh --phases qualification
```

The runner refuses to start unless the interpreter is Python 3.12 and uv is
0.14.0. It writes only to `--artifacts` (default `artifacts/canonical/`) plus
the git-ignored local state the checks create (`.venv`, `node_modules`, build
output). Application code, baselines, workflows and secrets are never modified.

## Phases and the CI jobs they mirror

| Phase | Checks | CI counterpart |
|---|---|---|
| `gates` | `scripts/tests` discovery suite, static migration audit | `ci.yml` `test` job, bare-interpreter steps |
| `backend` | `uv lock --check`, `uv sync --locked --group dev`, native bindings, typing policy gate, OpenAPI schema/diagnostics, missing-migrations, fresh-database migrate, migration baseline preflight, Django system checks, node-ID manifest, parallel lane, serial-only lane, coverage combine, lane-matrix gate, run certification, global coverage ratchet, optional differential coverage | `ci.yml` `test` + `coverage-gates` |
| `lint` | Ruff check/format, localization, product language, Flake8 baseline, local imports, escape hatches, image pinning, architecture boundary, architecture issue-state refresh, exception policy, template lint, inline-style policy | `ci.yml` `lint`, `template-lint`, `inline-style` |
| `docs` | `mkdocs build --strict` | `ci.yml` `docs` |
| `frontend` | `npm ci`, unit tests, `build:all`, `tsc --noEmit`, ESLint, Stylelint | `ci.yml` `frontend`, `stylelint` |
| `security` | `security_gate.py validate`, security-gate tests, checksum-verified Trivy + Gitleaks, Trivy dependency scan with the medium threshold, Gitleaks allowlist and history scan | `security.yml` |
| `docker` | Docker CLI/Compose versions, smoke helper tests and YAML validation, production image build, `scripts/docker-smoke-test.sh` | `docker-smoke.yml`, `image-drift.yml` build step |
| `pg16` | migrate, migration baseline preflight, server version + `btree_gist`, reservation overlap suite | `runner-validation.yml` `postgresql-16-compatibility` |
| `qualification` | migration rehearsals, full demo-seed qualification | `ci.yml` `migration-qualification` (relevant change sets only) |

## Reading the result

Each step prints one line and records one row in `summary.tsv` /
`summary.md`; the full output of every step is in `logs/NN-<step>.log`.

| Status | Meaning |
|---|---|
| `PASS` | The command exited 0. |
| `FAIL` | The command exited non-zero. The run continues so every finding is recorded. |
| `SKIPPED` | A prerequisite of this step failed (for example a test lane failed, so the coverage gates have nothing to read). |
| `UNAVAILABLE` | The capability is genuinely missing, with the reason: Docker daemon unreachable, or `gh` unauthenticated for the architecture issue-state refresh. It is never reported as passing. |

Exit status is 0 only when no step is `FAIL`; `SKIPPED` and `UNAVAILABLE` rows
must be read explicitly from the summary.

The backend artifacts are the same files CI publishes:
`junit-parallel.xml`, `junit-serial-only.xml`, `node-ids.txt`,
`coverage-parallel.json`, `coverage-serial-only.json`, `coverage-lanes.json`,
`coverage-combined.json`, `.coverage.*`, `openapi/`, and `security-tools/`.

The global coverage ratchet reads `coverage-lanes.json`. The differential
coverage gate reads `coverage-combined.json`, matching `ci.yml`
`coverage-gates`: it is the union of both lanes plus
`.coverage.qualification` when a qualification coverage data file is present in
the artifacts directory (produced by the `qualification` phase), and the
ordinary lane report otherwise. The combined report is built after the optional
qualification phase. Limitation: qualification coverage written by a separate
runner invocation contributes only if that `--artifacts` directory still holds
`.coverage.qualification`; a run without the qualification phase measures the
lanes only, exactly like a CI run whose change set does not require
qualification.

## What the runner does not cover

- **E2E (Playwright)** — `.github/workflows/e2e.yml` needs a Chromium browser
  runtime plus the `mock-oauth2-server` OIDC provider. Neither is provisioned
  by this image; the runner does not execute E2E and never reports it as
  passed.
- **Release workflow** — `release.yml` publishes images, SBOMs and release
  metadata; it is a release action, not a verification check.
- **Hosted-runner provisioning** — GitHub Actions images and hosted caches are
  out of scope; the stack reproduces the repository-side toolchain they use.

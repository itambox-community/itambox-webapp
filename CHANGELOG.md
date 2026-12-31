# Changelog

Notable user-visible, operational, compatibility, and security changes to ITAMbox are recorded here. Internal refactors and routine dependency updates are omitted unless they change supported behavior or deployment requirements.

This changelog follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Public tags use dotted prereleases such as `v1.0.0-alpha.1`; Python metadata maps the same identity to its PEP 440 form (`1.0.0a1`) where required.

## [Unreleased]

## [1.4.0] - 2026-12-31

Minor release adding an encrypted Admin Config UI for SSO, login discovery and Intune, structured event-rule conditions with webhook snapshots and Teams/Slack payload formats, a discovery upsert API, and structured component specifications. Starting with `1.4.0`, direct multi-version upgrades within `1.x` are supported from `v1.0.0`, and container startup migrations run behind a PostgreSQL session advisory lock. Includes seven database migrations (`assets.0010_assetdiscoverylink`, `core.0006_tenantintegrationconfig_tenantlogindomain_and_more`, `extras.0009_event_facts`, `extras.0010_webhook_payload_snapshots`, `extras.0011_webhook_payload_formats`, `inventory.0003_normalize_component_specs`, `users.0003_useraccountsecuritypermission`).

### Added

- **Encrypted Admin Config UI for SSO, login discovery and Intune:** Added encrypted per-tenant configuration for OIDC, SAML, LDAP, login discovery and Intune with write-only secrets, connection tests, strict environment-variable precedence, and optional Intune sync schedules (#1258). Diagnostics probe targets through the pinned, address-validated transport, UI-managed SAML metadata must be inline XML, and the LDAP connector is editable only by platform superusers.
- **Structured event-rule conditions:** Event rules now accept versioned `all`/`any` conditions with a closed operator vocabulary and allowlisted fields; legacy authored conditions without `"version": 1` are withdrawn and fail closed, with `python manage.py eventrule_withdrawn_report` listing affected rules (#1259).
- **Webhook snapshots and chat payload formats:** Webhook endpoints now support secret-free curated object snapshots (`payload_profile`) and Slack Block Kit or Microsoft Teams Adaptive Card payloads (`payload_format`), including Teams Workflows/Power Automate URLs; defaults preserve the 1.x envelope and existing host detection (#1259).
- **Discovery upsert API:** Added `POST /api/assets/discovery/upsert/` for idempotent, single-tenant ingestion of externally discovered assets by MDM/RMM tools, with structured per-item results, dry-run previews, atomic batches, and dedicated RBAC and throttling (#1260).
- **Structured component specifications:** Component detail pages now render `Component.specs` as a Technical Specifications panel, backed by model and serializer validation and a migration that normalises legacy non-object values to `{}` (#1290, #1291).
- **Support FAQ and issue forms:** Added a support FAQ and replaced the bug-report and feature-request templates with structured Issue Forms covering artifacts, reproduction steps, environment details and secret warnings (#1281).
- **Multi-version 1.x upgrades and automatic startup migrations:** Starting with `1.4.0`, any intact published `1.x` database from `v1.0.0` onward can upgrade directly to a later `1.x` release without intermediate hops or a manual `EXPECTED_PENDING_IDS` list; legacy `v1.0.0-beta.5` preflight recognition is retired, so beta.5 installations must first step through `v1.0.0` or `v1.3.1` (#1334). Container startup now applies pending migrations behind a PostgreSQL session advisory lock: the official `docker-compose.yml` runs a dedicated one-shot `migrate` service (`restart: "no"`), standalone `web` starts default to `ITAMBOX_AUTO_MIGRATE=True`, Compose `app` keeps `ITAMBOX_AUTO_MIGRATE=False` with the read-only `--mode=verify` guard, and `worker` never migrates itself and uses `--mode=wait`.

### Changed

- **Toolchain alignment:** The runtime image build and CI pin `uv` 0.13.7, matching the latest published `dependabot-core` release so Dependabot can update `uv`-managed dependencies again, and `pyproject.toml` accepts `uv` `>=0.13.7,<0.15`; contributor and operator docs reference `0.13.7` (#1342).

### Fixed

- **HTMX-boosted navigation:** Fixed duplicated footers/sidebars, horizontal overflow and stale titles/toasts during boosted navigation on 11 page templates that already existed in `v1.3.1` (#1315, #1317).
- **Definition management views:** Creating a choice set or choice no longer returns HTTP 500, and retiring a local choice set no longer fails while resolving the retired definition (#1316, #1318).
- **N+1 query hotspots:** Eliminated confirmed N+1 queries on the license seat-assignment API list, the software, supplier and manufacturer detail tabs, and bulk receive (#1322, #1326).
- **LDAP sync timeout:** Tenant LDAP sync connections now apply `ldap.OPT_NETWORK_TIMEOUT` (default 10 seconds, configurable via `OPT_NETWORK_TIMEOUT`; non-integer or non-positive values are rejected), so an unreachable LDAP host fails fast instead of blocking the sync job (#1330).

### Security

- **Default Member role and account-security fields:** Newly provisioned SSO default roles now follow a fixed permission matrix: `Member` is read-only, `Manager` keeps `view`/`add`/`change`, and `Admin` keeps `view`/`add`/`change`/`delete` plus `users.change_user_account`. Changing an existing user's `email` or `is_active` now requires `users.change_user_account` in shared tenants, platform superuser/staff accounts cannot be administered by non-superusers, and bulk edit anchors every row to shared in-scope tenants (#1320, #1328).
- **Demo seed guard:** `python manage.py seed_data` now refuses to write data while `DEBUG=False` unless `--force` is passed, in every mode including `--skip-drop` (#1323, #1325).

### Upgrade

- Apply the seven first-party migrations with `python manage.py migrate`, or let the one-shot `migrate` service or container auto-migration run them; `inventory.0003` normalises legacy non-object `Component.specs` values to `{}` and its reverse is a no-op, while `users.0003` only registers `users.change_user_account`.
- Existing roles keep their grants until you tighten them: review legacy `Member` roles in the role matrix and grant `users.change_user_account` to legacy `Admin` roles or custom roles that should change existing users' `email` or `is_active`.
- Rewrite or clear authored legacy event-rule conditions (listed by `python manage.py eventrule_withdrawn_report`) before upgrading; environment-managed integration configuration keeps whole-entry precedence and remains read-only in the UI.

### Removed

- **Asset request auto-approval:** Removed the `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS` setting and its deprecated `REQUISITION_AUTO_APPROVAL_THRESHOLDS` fallback; asset requests now always stay pending for manual approval (#1329).
- **Capability-maturity system:** Removed the capability-maturity registry, Beta/Experimental badges and banners, the `manage.py capabilities` command, and the capability-maturity documentation (#1331).

## [1.3.0] - 2026-12-23

Minor release adding a one-command evaluation Compose stack and first-run setup checklist, an actionable offboarding workflow with PDF/CSV compliance exports, opt-in JSON structured logging and Prometheus `/metrics`, mandatory Valkey authentication and explicit proxy-header trust in production, and a real keyboard-driven `Cmd/Ctrl+K` command palette. Supported upgrade origin: `1.2.1`. No database migrations.

### Added

- **One-command evaluation stack and first-run setup checklist:** Added a clearly labelled non-production `docker-compose.eval.yml` stack (`db`, `valkey`, `eval-init`, `app`, `worker`) that generates ephemeral secrets, runs migrations, and provisions an evaluation superuser without requiring a `.env` file, alongside a dismissible superuser first-run setup checklist on the dashboard (#1254, #1272).
- **Actionable offboarding workflow & compliance exports:** Upgraded the `AssetHolder` offboarding tab into an operator-guided workflow with atomic, RBAC-enforced bulk hardware check-in, software license seat and SaaS subscription reclaim, pending custody receipt close/flag actions, and signed/dated PDF and formula-safe CSV compliance exports (#1255, #1275, #1276).
- **Observability (JSON logging & Prometheus `/metrics`):** Added opt-in single-line JSON structured logging (`ITAMBOX_LOG_FORMAT=json`) carrying `request_id` and `tenant_id` across HTTP requests and `TaskContext` background tasks, plus an opt-in, access-controlled Prometheus `/metrics` endpoint (`ITAMBOX_METRICS_ENABLED=True`, Bearer token or superuser session) exposing HTTP latency/counts, queue depth, and failed webhook/report delivery counts (#1256, #1273).
- **Keyboard-driven `Cmd/Ctrl+K` command palette:** Upgraded `command-k.ts` into an accessible modal command palette with full keyboard navigation, permission- and tenant-scoped quick actions and navigation derived from the core sidebar menu (covering Assets, Inventory, Procurement, Software, Compliance, Organization, Extras, and plugins), workspace switching, and live tenant-scoped global search results (#1257, #1274, #1278).

### Security

- **Bundled Valkey authentication:** `docker-compose.yml` now requires `ITAMBOX_VALKEY_PASSWORD` (failing closed before container start), configures `valkey-server --requirepass`, wires the password into `ITAMBOX_REDIS_URL`, and authenticates the Valkey healthcheck via `REDISCLI_AUTH` (#1256, #1273).
- **Explicit proxy-header trust:** Gated `SECURE_PROXY_SSL_HEADER` in `core/settings/prod.py` behind an explicit `ITAMBOX_TRUST_PROXY_HEADERS` toggle (default `False` → `None`) instead of trusting `X-Forwarded-Proto` unconditionally (#1256, #1273).

## [1.2.1] - 2026-12-22

Patch release hardening tenant authorization, encryption key rotation, rate limiting, and form scoping, while fixing GraphQL read-only tokens, PWA precache keys, `Asset` N+1 properties, and frontend bundle splitting. Supported upgrade origin: `1.2.0`. No database migrations.

### Security

- `MembershipBackend._object_tenant()` and `StrictTenantPermission` now resolve `tenant_lookup` via `instance_tenant(obj)`, and the five `tenant_lookup` models missing `@property def tenant` (including `AssetMaintenance`) now expose it — closing a cross-tenant write gap in group and all-accessible scopes (#1236, #1248).
- Unified SCIM bearer authentication across tenant and provider endpoints, closing the pre-auth `"Provider not found."` slug existence oracle (#1239, #1248).
- Hardened `ITAMBOX_ALLOWED_HOSTS` parsing with `.strip()` and extended `RateLimitMiddleware` to cover `/admin/login/` and POST `/accounts/mfa/` (#1240, #1250).
- `rotate_encryption_keys` now rotates persisted `WebhookDelivery.target_secret` snapshots alongside endpoint secrets so retired keys can be dropped cleanly (#1241, #1251).
- Closed remaining unscoped form and view querysets discovered while burning down `scripts/escape_hatch_baseline.json` from 680 entries to zero (#1246, #1253).
- Upgraded `pypdf` (`7.4.2`, CVE-2026-150312), `svglib` (`2.6.0`, CVE-2026-137952), and `sqlparse` (`0.6.1`, CVE-2026-112307) to patched releases.

### Fixed

- Validated `?switch_tenant_group=` IDs in `TenantMiddleware` and self-healed malformed session values in `_resolve_superuser_scope()`, preventing persistent HTTP 500s on bad query parameters (#1237, #1248).
- Allowed read-only API tokens (`write_enabled=False`) on the read-only `POST /graphql/` endpoint (#1238, #1248).
- Aligned `service-worker.js` precache URLs with `asset_version` query stamps so static assets match their browser cache keys (#1242, #1250).
- Avoided per-instance N+1 queries on `Asset` model properties (`current_warranty_end`, `total_cost_of_ownership`, `is_modular`, `has_active_assignment`) when prefetched or annotated (#1245, #1250).
- Fixed 1.2.0 documentation drift in `README.md`, `installation.md`, and `capability-maturity.md` (#1247, #1250).

### Changed

- Split dashboard (`echarts`) and scanner/gridstack assets out of the global `itambox.js` bundle (`617.7 KB` → `83.7 KB`), and replaced all 74 residual `.csp-style-*` hash classes with semantic SCSS utilities (#1243, #1252).
- Removed the duplicate `serialize_object()` implementation in `itambox/utils.py` in favor of `core.serialization.serialize_object` (#1244, #1250).

## [1.2.0] - 2026-12-21

Minor release promoting the plugin system (`platform.plugins`) to Stable/always-on, retiring the remaining `type-library` and `MANAGEMENT_LIBRARY` remnants, and updating the runtime image and toolchain. Supported upgrade origin: `1.1.3`. Includes two reversible database migrations (`assets.0009_remove_library_management_kind`, `extras.0008_remove_library_management_kind`).

### Changed

- Promoted the plugin system capability (`platform.plugins`) from Experimental/opt-in to **Stable/always-on** with zero configured plugins as the default state (#868, #876, #1233). The Stable plugin API inventory (`scripts/plugin_api_manifest.json`) remained unchanged across the 1.0 → 1.1 release cycle, `PluginModel` stays Private (#878), and full qualification-stack evidence was recorded for `plugins --check` skip/abort forecasting (#874), install/upgrade/disable/re-enable (#873), and restore-first rollback (#877) using `itambox-plugin-reference`. Attributes explicitly marked Experimental (`django_apps`, `middleware`, `signature_providers`) remain outside the 1.x compatibility promise.
- Retired remaining references to the archived external `type-library` repository and removed the obsolete `MANAGEMENT_LIBRARY` (`"library"`) management kind left over from #768, along with its PostgreSQL hard-delete trigger branch and stale German locale entry (#1229). The core specification vocabulary and Asset Type YAML bulk importer remain unchanged.
- Dependency and toolchain refresh: `uv` 0.14.0 (#1224), `github/codeql-action/upload-sarif` 4.39.7 (#1222), `@playwright/test` 1.66.1 (#1223), and `semver` 7.8.6 (#1211).

### Security

- Upgraded `passwd` and `login` shadow account tools in the runtime container image to current `bookworm-security` builds (#1221, #1225).

## [1.1.3] - 2026-12-21

Patch release fixing plugin compatibility with core archive system checks and detail-page template panels. Supported upgrade origin: `1.1.2`. No database migrations.

### Fixed

- Excluded active plugin-owned reverse relations and soft-deletable models from the `core.E003` / `core.E004` archive system checks so plugin models referencing `organization.Tenant` or other core roots do not block `manage.py migrate` or `manage.py check` (#1226, #1228).
- Rendered `left_panel`, `full_width_panel`, and `right_panel` `{% plugin_template_content %}` hooks inside `asset_detail.html` and `assetrequest_detail.html` (#1230, #1232).

## [1.1.2] - 2026-12-20

Patch release fixing tenant-scope enforcement for generic foreign keys and validation of invalid webhook URL ports. Supported upgrade origin: `1.1.1`. No database migrations.

### Security

- Generic-FK writes now validate their target through the active explicit scope (`for_scope(Scope.current())`), fail closed for models whose manager cannot scope, enforce declared content-type limits, and derive `JournalEntry` tenant ownership through `tenant_lookup`. This prevents cross-tenant assignment and journal targets in group and all-accessible scopes and for derived-tenant models (#1216, #1218).

### Fixed

- Webhook URL validation now converts invalid or out-of-range ports (for example `:99999`) from raw `ValueError` failures into Django validation errors, returning HTTP 400 instead of HTTP 500 across model `full_clean()` and API create/update paths (#1215, #1217, #1219).

## [1.1.1] - 2026-12-15

Patch release with fail-closed environment selection, the PostgreSQL driver migration to `psycopg` v3, and CI and dependency maintenance. Supported upgrade origin: `1.1.0`. No database migrations.

### Security

- An unrecognised `ITAMBOX_ENV` value (for example `production` or `staging`) now aborts startup with `ImproperlyConfigured` instead of loading the base settings with the development fallback secret key. Only `dev` and `prod` are accepted; unset still defaults to `prod` (#1202, #1206).
- Production settings declare `SESSION_COOKIE_SAMESITE` and `CSRF_COOKIE_SAMESITE` as `Lax` explicitly.
- New production system check `core.W008` warns when a tenant LDAP `SERVER_URI` uses plaintext `ldap://` without `START_TLS`. The `.env.example` and installation guide examples now use `ldaps://`.

### Changed

- The PostgreSQL driver moves from `psycopg2-binary` to `psycopg` v3 (`3.3.10`) (#1203, #1208). Linux and container builds use the compiled `psycopg[c]` against the system `libpq5`; local development on Windows and macOS uses `psycopg[binary]`. Source checkouts on Linux need `libpq-dev` before `uv sync --locked`.
- CI and contributor hygiene (#1205, #1207): removed the unused `factory_boy` development dependency (and transitive `faker`), dropped stale `master` workflow triggers, corrected a stale CI test-count comment and `AGENTS.md`, and added `make docs-gap-check`.
- Dependency and toolchain refresh: `uv` 0.13.15 (#1177), `graphiql` 6.1.0 with updated `THIRD-PARTY-NOTICES.md` (#1174), `autoprefixer` 10.7.1 (#1176), `@typescript-eslint/*` 8.76.0 (#1175), and `github/codeql-action/upload-sarif` 4.39.6 (#1173).

## [1.1.0] - 2026-12-15

Minor release focused on tenant-isolation verification, hardened Compose and container defaults, domain and frontend cleanups, and tighter lint/typing gates. Supported upgrade origin: `1.0.6`. No database migrations.

### Security

- Fixed five cross-tenant data leaks caught by the new black-box tenant-isolation canary crawler:
  - `TokenAuthentication` now binds the authenticated user (`set_current_user`) alongside the tenant context so REST API token requests isolate `TenantGroup` listings, detail lookups, and serializer PK validation.
  - Static and callable `User` dropdown filters (`AssetReservationFilterSet.created_by`, `ObjectChangeFilterSet.user`, `UserGroupFilterSet.members`, `MembershipFilterSet.user`) now scope choices to users with a membership in the active tenant scope instead of listing accounts across all tenants.
  - `TenantGroupFilterSet.parent` and `TenantFilterSet.group` now evaluate through `TenantGroup.objects.for_scope(Scope.current())`.
  - `UserGroupFilterSet.grants_tenant` and `UserGroupFilterSet.roles` now narrow to the caller's accessible tenants for non-superuser group admins while keeping full visibility for global superusers.
  - Inventory catalog and stock list views (`Accessory`, `Component`, `Consumable`) now scope `AssetHolder` filter/context lookups to the active tenant scope.
- Added a black-box tenant-isolation canary crawler covering all registered UI list/detail views, REST collections/details, and GraphQL query fields, including a fault-injection self-test.
- Extended the escape-hatch AST gate across tasks, GraphQL schemas, signals, filters, and auth backends, and added static coverage for unscoped `Model.objects` reads on explicit-scope models.

### Operational changes

- Hardened default Compose and container image settings (see [1.0.6 to 1.1.0 upgrade notes](itambox/docs/operations/upgrades.md#106-to-110)):
  - `docker-compose.yml` now binds the app port to `127.0.0.1:8000:8000` by default (override with `ITAMBOX_BIND_ADDRESS` if exposing directly).
  - Added a `HEALTHCHECK` to the container image (`/health/`) and a worker health check for `qcluster`.
  - Bounded Valkey cache memory (`--maxmemory 256mb --maxmemory-policy allkeys-lru`, configurable via `VALKEY_MAXMEMORY`).
  - Added Gunicorn worker count and request-recycling defaults (`WEB_CONCURRENCY`, `GUNICORN_MAX_REQUESTS`, `GUNICORN_MAX_REQUESTS_JITTER`).

### Changed & fixed

- Unified request-scoped contextvar lifecycle and `TenantGroup` tree caching, and removed N+1 queries across SCIM, organization, asset, and object detail changelog views.
- Extracted dedicated service and runner layers for asset requests (`assets/services/requests.py`), bulk asset tasks (`assets/tasks/bulk_runner.py`), and subscriptions (`subscriptions/services.py`, with UI/REST `JournalEntry` parity and single-lock renewals), and unified inventory family views onto shared base views.
- Passed `request` on API asset checkouts for parity with UI checkout flows.
- Split `organization/models.py` and `extras/{models,forms,views}.py` into topic packages with preserved external imports and zero migrations.
- Decoupled inventory tabs and modals from generic `object_list`, scoped `htmx:afterSettle` handlers to `evt.detail.target`, extracted `sign_portal` JS to TypeScript, removed `.csp-style-*` debt, and stamped vendor frontend assets for cache busting.
- Migrated remaining Flake8 `B`/`E`/`F`/`W` rules to Ruff, narrowed Flake8 to `C901` with `disable-noqa = true` so `# noqa: C901` cannot bypass the complexity ratchet, and expanded whole-module mypy checking from 15 to 26 modules.
- Rewrote `README.md` for clarity and removed unused legacy static screenshots under `assets/screenshots/`.

## [1.0.6] - 2026-12-14

Patch release hardening explicit tenant scoping, transactional integrity, audit state handling, frontend HTMX swaps, and container/CI hygiene. No database migrations.

### Security

- Explicit tenant scoping (`for_scope(Scope.current())`) is now consistently enforced across generic UI views, recycle-bin restore/purge, nested/GFK serializers, background job access, asset check-in/check-out/disposal services and bulk tasks, procurement line writes, subscription and license seat assignments, compliance receipts, inventory bulk checkouts, organization tenant views, and attachment/dashboard queries.
- API tokens now require an explicit or active tenant and fail closed rather than falling back to an arbitrary tenant record.
- Tenant OIDC configuration resolution uses strict per-tenant validation without inheriting global OIDC credentials.
- `CSPMiddleware` validates session-bound nonces instead of reflecting client-supplied header values and drops the unused external font allowlist entry. `TenantMiddleware` rejects malformed `switch_tenant` query parameters before touching the session, and `CurrentUserMiddleware` releases contextvars across `BaseException`.
- REST delete operations now preserve `changelog_message` on the audited row, `ChangeLoggingMixin` resets transient audit attributes after `save()`/`delete()`, and bulk edits run atomically with row locks and audited tag updates.

### Fixed

- Hardware asset `checkin_asset` locks the asset and active assignment row under `transaction.atomic()`, `dispose_asset` isolates the disposal insert in a nested savepoint so concurrent-disposal races report a clean validation error on PostgreSQL, `Asset.issuable()`/`has_active_assignment` ignore soft-deleted active assignments, kit license checkout routes through `checkout_license`, and multi-quantity asset request group creation rolls back atomically on child failures.
- Inventory bulk checkouts isolate per-item failures with nested savepoints, and the low-stock dashboard widget evaluates distinct models without double-counting items across multiple stock locations.
- Object detail HTMX refreshes swap `#page-content-wrapper` rather than replacing `document.body`.

### Changed

- The runtime container image drops build-only dev headers and installs runtime shared libraries explicitly; `.dockerignore` excludes local build artifacts and caches.
- Frontend asset build caching and CI workflow checks are tightened for deterministic builds.

## [1.0.5] - 2026-12-13

Patch release with the gate-health work from the 1.0.4 review. No database migrations.

### Security

- The `generic-api-key` findings that accounted for 26 of the 30 entries in `security/suppressions.json` are replaced by a content allowlist in `.gitleaks.toml`. It matches the exact text shape of the seeded vocabulary keys, is anchored at both ends, carries no path exemption, and a regression test proves that a synthetic secret in the same file shape is still reported. The four remaining suppressions carry `review_on 2027-03-05`.
- The note dashboard widget no longer renders Markdown through the `extra` extension bundle, which included `attr_list` and turned a trailing `{: … }` line into real attributes (`onmouseover`, `class`, `data-*`). The remaining `extra` members are listed explicitly, so the formatting surface is unchanged.

### Changed

- Suppression review cycles move from a fortnightly to a quarterly rhythm: `review_on` now sits seven days before `expires_on` instead of fourteen days after the previous renewal.
- `scripts/suite_baseline.json` records the suite it actually has: 9,142 executed tests instead of 2,466. A renamed test directory or a `python_files` mismatch can no longer hide most of the suite behind a green tick.
- CI runs of superseded pull-request pushes are cancelled through a workflow-level `concurrency` group. Merge-queue and push runs keep their own group and are never replaced.
- `AGENTS.md` documents explicit tenant scoping — `ExplicitScope*` managers, unscoped `Model.objects`, `.for_scope(Scope.current())` on read paths — instead of the retired ambient-scoping model, and no longer carries a byte-order mark or mojibake. The cost-centre and plugin-migration pages drop the same stale claim.

## [1.0.4] - 2026-12-12

Patch release with the 1.0.4 security and dependency refresh. No database migrations.

### Security

- Django moves from 5.2.17 to 5.2.20, closing nine advisories published against the pinned release: a critical SQL injection in range and `in` lookups, a high-severity arbitrary file creation through `RasterField`, and seven medium-severity issues in the admin changelist, the geometry types, cache-key normalization and HTML truncation. Every one of them patches in 5.2.19 or 5.2.20, and the version stays inside the supported `>=5.2,<5.3` range.
- The `minimatch` override moves from 11.0.8 to 11.0.10, closing CVE-2026-141514. The package is reachable only through the development toolchain.
- The governed suppressions for `braces` 3.0.3 (CVE-2026-93687) and `picomatch` 4.0.7 (CVE-2026-112366) are renewed through 2027-01-09. Neither advisory records a fixed release and both packages are development-toolchain only; #627 continues to track the removal.

### Changed

- Dependency and toolchain refresh: uv 0.13.14, eslint 10.17.0, @playwright/test 1.66.0, @axe-core/playwright 4.14.1, gridstack 14.1.1 and tom-select 2.7.0. The uv pins in the Dockerfile, `[tool.uv]`, the CI workflows, the contributor documentation and the release image policy move together.
- GitHub Actions pins: `astral-sh/setup-uv` 10.4.2, `actions/setup-node` 7.2.0 and `github/codeql-action/upload-sarif` 4.39.5.
- The bundled compose stack pins the current `valkey/valkey:9-alpine` digest.
- `THIRD-PARTY-NOTICES.md` records the shipped licence text of the refreshed vendored packages, including the copyright year in `gridstack` 14.1.1 and the unfilled Apache-2.0 appendix in `tom-select` 2.7.0.

### Upgrade

- `v1.0.3` is the declared supported upgrade origin for `v1.0.4`. No new database migrations are introduced; existing migration baselines and event-outbox state remain valid.
- PostgreSQL 18 remains the supported database major. PostgreSQL 19 is deliberately not part of this patch release: the new major changes the data directory layout and needs its own upgrade runbook, so it is scheduled for a minor release.
- xhtml2pdf remains at 0.2.17. Version 0.2.28 hangs the PDF renderer tests; this remains a known upstream limitation.

## [1.0.3] - 2026-11-18

Patch release with background-job lifecycle fixes, the final v1.0.2 restore/upgrade drill and the 1.0.3 dependency refresh. No database migrations.

### Fixed

- CSV imports now commit imported rows, import logs and the terminal Job status in one transaction. A logging or status-save failure rolls the data back instead of leaving imported rows behind a running Job, while partial successes, skipped rows and validation errors keep their existing semantics. The failure path reads the committed Job status from the database rather than trusting a Python object.
- The CSV setup-failure handler now locks the Job row and re-checks its status before writing `failed`, so a concurrent worker that completed the import keeps its `completed` status and result. The first import log after `mark_running()` is inside the task's failure boundary; a failure there records the Job as failed instead of leaving it running for a later delivery to skip.
- Async CSV confirmation now publishes through the ORM broker inside the preview-claim transaction. The preview claim, Job and queue row commit or roll back together, so a failed enqueue cannot consume the preview while leaving a pending orphan Job. Non-ORM brokers keep the on-commit handoff.
- A label-PDF task whose `TaskContext` setup fails classifies the failure. A transient database or broker error leaves the pending Job claimable for redelivery; a durable permission or tenant refusal resolves only a still-pending Job as `failed` with `[terminal] labels.setup_failed`. Missing, running, completed and already-failed Jobs are left untouched. The terminal failure write runs in a fresh audit context with its own request id and restores the surrounding context.

### Changed

- Dependency and toolchain refresh: pypdf 7.0.1, Strawberry GraphQL 0.341.2, htmx 2.0.11, sass 1.108.2, ruff 0.17.5, stylelint 18, pytest-cov 7.1.0 and uv 0.13.8. The stylelint 18 configuration peer and the uv pins in CI, Docker and documentation move together; the pre-commit ruff hook now matches the CI version.
- The dependency security gate is unblocked for the `picomatch` development-toolchain finding. The repository pins picomatch 4.0.7 and carries a time-boxed governed suppression through 2026-12-15; no suppressed scope, finding or owner changed.
- The final v1.0.2 to v1.0.3 candidate restore/upgrade drill is recorded in the [upgrade qualification record](itambox/docs/operations/upgrade-qualification.md). The earlier v1.0.1 to v1.0.2 drill remains the migration-pair evidence.

### Upgrade

- `v1.0.2` is the declared supported upgrade origin for `v1.0.3`. No new database migrations are introduced; existing migration baselines and event-outbox state remain valid.
- xhtml2pdf remains at 0.2.17. Version 0.2.28 is deliberately excluded because its PDF rendering path hangs the renderer tests; this is a known upstream limitation, not a migration or deployment requirement.

## [1.0.2] - 2026-11-15

Patch release with two database migrations and seven fixes. Apply the migrations for this revision; the upgrade note below names both new migrations and the event rows that intentionally end up dead.

### Security

- GraphQL relations are authorized against the scoped queryset of the requested object, so a group-bound supplier, contact, or other catalog row is no longer exposed through a related field when the user lacks the object permission. The relation check combines scope membership with the object permission and fails closed when the scope cannot be resolved.

### Fixed

- Nested license data is serialized only when the caller holds `licenses.view_license` for the license. List and group scope both fail closed, so seat assignments no longer disclose a license through a related object.
- Import confirmation claims a server-side preview atomically in the same transaction that creates the import job. Two concurrent confirmations of the same preview can no longer import it twice; the preview is bound to the user, model, and tenant that produced it.
- Legacy outbox events without a tenant are repaired from the referenced object during the upgrade. Direct and indirect tenant anchors are reconstructed; events whose owning tenant cannot be proven from the current row or from recorded `tenant_scope` provenance become `dead` with `last_error_class="outbox.backfill_unassigned"` instead of running global rules. Models with no tenant anchor remain legitimate global events, and new events record their scope at emission.
- The event rule index is built once per transaction and published only from committed data, with generation-checked cache values. Rule writes still invalidate immediately and at commit, a rollback publishes nothing, and a cache outage falls back to reading the rules from the database.
- Operational health reports recent event rule errors instead of keeping the check degraded forever. The window is configurable with `ITAMBOX_HEALTH_EVENT_RULE_ERROR_WINDOW_HOURS` (default 24 hours), and failures are grouped by exception class.
- Abandoned import previews are removed by a scheduled, idempotent cleanup task. Spent or expired rows are deleted in bounded batches; a fresh, unconsumed preview is never touched, so the atomic confirmation path is preserved.

### Removed

- The unsafe `run_jobs` management command was removed. It could mark a job successful without running a handler and was documented as unusable for queue recovery; the django-q2 worker and `operational_health` remain the supported path.

### Upgrade

- Apply `core.0005_import_preview` and `extras.0007_backfill_event_tenant`.
- After the upgrade, review rows with `status = 'dead' AND last_error_class = 'outbox.backfill_unassigned'`: they are legacy events whose owning tenant could not be reconstructed. They fire no rules and are not retried. Review them before enabling rule-heavy automation.
- `v1.0.1` is the declared upgrade origin for `v1.0.2`; the run is recorded in the [upgrade qualification page](itambox/docs/operations/upgrade-qualification.md).

## [1.0.1] - 2026-11-14

Patch release with two schema changes — notification tenant scoping and the event outbox — plus release-workflow hardening and import/pagination fixes. Apply the migrations for this revision; the notification visibility rule for existing rows is described below.

### Fixed

- In-app notifications are now scoped to tenants. Each notification carries a kind (`tenant`, `personal`, `global`) and tenants receive and read tenant notifications only while a live role grant covers the tenant. A bare or deactivated membership no longer receives or reads them, system-wide event rules on a tenant object notify that tenant only, and the inbox list, unread badge, dropdown and detail view share one visibility rule. Upgrade note: notifications created before the upgrade become hidden (`legacy`) and expire with the retention window (90 days by default); during a rolling deploy, in-app messages written by workers still on the old version are hidden in the same way.
- The PostgreSQL 16 to 18 runbook now keeps `compose.pg18-volume.yml` referenced for every Compose command after the switch, documents `COMPOSE_FILE` for permanent operation, and replaces the `pg_upgrade` steps with a sequence verified on a PostgreSQL 16 cluster: extracted 16 binaries and share files, a target cluster initialized with matching data checksums, and a writable copy of the old data directory.
- Bulk import: every preview is stored under its own single-use id and bound to the user, the workspace and the target model. Confirming imports the rows of the preview that was named, and only in the workspace that produced it, so two tabs or a workspace switch can no longer import the wrong file or the wrong tenant.
- Bulk import: a failure while creating the completion notification no longer marks a committed import as failed, so the operator is not prompted to retry a write that already happened.
- List pagination counts rows exactly, so the last page reports consistent bounds (for example "Showing 101-123 of 123") instead of clamping to a former count cap. The REST paginator keeps `ITAMBOX_PAGINATOR_COUNT_CAP`.

### Changed

- The release workflow accepts protected `release/X.Y` maintenance branches, rejects a version that does not belong to the branch's line or is already published, and verifies provenance against the actual release ref. It scans both platform manifests and attests one SPDX SBOM per platform manifest digest. The download archive is now named `itambox-<version>-linux-amd64.tar.gz` and the release ships both platform SBOMs.
- The support policy describes the current and previous minor lines instead of a single-latest-line rule, and the upgrade policy declares supported origins per target release instead of deriving them from tag order.
- `v1.0.0-rc.2` is the declared supported upgrade origin for `v1.0.0`. A restored rc.2 database was qualified against the published 1.0.0 image, covering preflight, migration, system check, health, login, the asset list and the worker cluster; the record is in the [upgrade qualification page](itambox/docs/operations/upgrade-qualification.md).

## [1.0.0] - 2026-11-12

ITAMbox 1.0.0 is the first stable release. The 1.0 feature scope is complete; the documented stable API surface stays compatible within 1.x, while capabilities marked **Beta** may still change in minor releases. Follow the [upgrade guide](itambox/docs/operations/upgrades.md), keep a tested backup, and run the migrations for your target revision.

### Added

- `THIRD-PARTY-NOTICES.md` and `LICENSES/` now document the frontend components redistributed in the container image (`@tabler/core`, `tom-select`, `gridstack`, `@mdi/font`, `@fontsource-variable/inter`, `htmx.org`, `bootstrap`, `html5-qrcode`, `graphiql`), with each package's pinned version, SPDX license identifier, copyright line, and verbatim license text; the runtime image ships both alongside the existing `NOTICE`/`LICENSE`.
- Project metadata now declares an SPDX `license = "Apache-2.0"` with `license-files = ["LICENSE"]`.

### Changed

- Narrowed the supported Python range to `>=3.12,<3.13`: project metadata, the README, CONTRIBUTING.md, and DEVELOPMENT.md now state plainly that 3.13 is not yet supported, matching the interpreter CI and Docker actually run.

### Removed

- Removed the `SECURE_BROWSER_XSS_FILTER` production setting. Django 5.2 no longer defines it, so it configured nothing; the `X-XSS-Protection` header it used to send is ignored by every currently supported browser.

### Security

- GraphQL supplier relations on assets, licenses, accessories and subscriptions now return `null` unless the caller holds `assets.view_supplier`. A subscription assignment's subscription relation also returns `null` without `subscriptions.view_subscription`, so assignment access alone no longer exposes subscription details.
- GraphQL: `LicenseNode.software` now returns `null` and `ManufacturerNode.softwareProducts` returns an empty list unless the caller holds `software.view_software`; holding the license or asset-type entry-point permission no longer reveals the software catalogue. `LicenseNode.software` is now nullable in the published schema (#1055).
- GraphQL: specification definitions are configuration data and need their own permissions. `AssetType.fieldsets` and `Category.defaultFieldsets` (including through accessories, consumables, components and asset types) return an empty list unless the caller holds `extras.view_customfield`, and `FieldNode.choiceSet` returns `null` unless the caller holds `extras.view_customfieldchoiceset`. `choiceSet` now prints after `targets` in the published SDL; the type and nullability are unchanged.
- GraphQL: `SpecificationDefinition.sections` returns an empty list and `SpecificationEntry.definition` returns `null` unless the caller holds `extras.view_customfield`, so the owner's permission no longer reveals field definitions through these paths. `SpecificationEntry.definition` is now a resolver field and prints after `state` in the published SDL; type and nullability are unchanged (#1042).

## [1.0.0-rc.2] - 2026-11-05

### Security

- Tenant isolation now follows the row's source and target tenant for inventory assignments and consumptions, so stock movements can no longer appear in another tenant's lists.
- Reverse tables on global catalogues and shared detail pages now resolve their child rows through the active scope. This covers tags, alert rules, report templates, contacts and contact assignments, asset lifecycle children, webhook event rules, alert-rule channels, user memberships and asset-request sub-requests.
- The ObjectChange detail view requires the same view permission as its list and resolves the object through the active scope; a foreign change PK now answers 404 instead of rendering another tenant's snapshot.
- A GraphQL token bound to one tenant can no longer widen its read scope through `requestedScope` or `all_accessible`; the token tenant remains a hard boundary.
- The ambient tenant scope is read-only and exception-safe, so a failed request cannot leak a tenant binding into later work.
- Tenant users can read shared/global rows but can no longer edit, delete, bulk-edit, bulk-delete, restore, purge, or attach files to them through the generic UI. Foreign tenant rows remain blocked.
- SCIM: a tenant token no longer attaches an existing global or foreign user by username alone. Existing users are linked only through a tenant-owned holder with the same UPN or a matching tenant membership `externalId`; other requests return 409 `uniqueness`.
- Scheduled-report Run now and Retry delivery resolve the schedule through the active scope, so a foreign schedule PK cannot trigger generation or delivery.
- Custom reports now have bounded template size, output size and render time; recursive templates and deeply nested table spans are rejected or clamped instead of blocking the worker.
- Remote images are removed from report output, while embedded `data:` images and same-origin relative/static media stay available. This prevents report data from being fetched by mail clients or a downloaded HTML file.
- Chart labels, titles and display strings are escaped before the chart is rendered through the template's `|safe` path; a regression test now guards the invariant.
- The release image upgrades `apt` and `libapt-pkg6.0` to the current `bookworm-security` build, clearing the fixed `CVE-2026-109518` finding from the image scan.
- Item detail pages for accessories, consumables and components resolve stock pools through the active scope, and location/site/region/site-group detail tables resolve their assets, child locations and sites the same way. A global catalogue item no longer exposes another tenant's stock pool through its detail page.
- Inventory availability is calculated per request scope. `total_stock`, checked-out/consumed/allocated quantities and `available` no longer sum raw reverse relations across tenants; the item list, detail, REST list/detail and checkout/allocation locks use the scoped annotations. The hardware inventory report uses the report's authorized tenant set.
- Delete guards keep blocking on the complete reference set but only show the visible count. A deletion blocked solely by references outside the operator's scope now returns a neutral message instead of naming or counting foreign rows.
- Organization list counts for regions, site groups, sites and locations are scoped to the active tenant, so the shared list pages no longer disclose aggregate counts from other tenants.

### Fixed

- The German UI keeps the application label **Core** instead of translating it to “Kern”.
- Report chart output remains readable when category labels contain HTML-significant characters.

## [1.0.0-rc.1] - 2026-11-02

### Upgrade requirements
- The supported upgrade origin for this release is `v1.0.0-beta.6`; version skipping remains unsupported. The named `supported-predecessor-beta5` state is still recognized by `migration_baseline_preflight` for a database that has not yet applied the post-transition migrations.

### Added
- Labels print for accessories, components, consumables and locations as well as assets, through one print page (`/labels/<app>/<model>/`) reached from every labelled object's detail page and from the list and detail-tab selection toolbars. Up to 25 labels return as an inline PDF; larger selections (up to 1,000) run as a background job with the same engine. A built-in QR label is always available, so printing works without any saved template.
- Label templates declare the object types they print for and are offered only for those types; the template detail page now shows its settings.
- External e-signature providers work end to end. A provider, contributed by a plugin through the new Experimental `PluginConfig.signature_providers`, starts signing only after ITAMbox has verified the holder on its own signing page, and reports the decision through an authenticated callback (`/compliance/custody/providers/<config id>/callback/`) or the holder's browser return. ITAMbox re-checks, records and seals every decision on one path, whichever provider produced it. Provider account details live in the new per-tenant **Signature Provider Configs**, with an optional install-wide default that only platform administrators manage. Secrets are stored encrypted, never shown again, and covered by `rotate_encryption_keys`. Checkout now always e-mails ITAMbox's signing link instead of a provider link. Before, the provider hook was called at checkout and again on every visit, the provider link bypassed the holder check, and no provider could ever complete a receipt.

### Changed
- A label's code identifies exactly one object: with `ITAMBOX_BASE_URL` set it encodes the object's absolute detail URL (a phone camera opens it directly), otherwise `itambox://<app>.<model>/<id>`. The global scanner resolves these for every labelled type under that type's view permission, so stock-only users can scan bin and location labels. Labels printed before 1.0 (`itambox:<tag>`, `itambox://asset/<id>`) keep resolving.
- **Breaking for bookmarks and integrations:** the asset-only label routes (`/assets/<id>/print/`, `/assets/<id>/print/<template>/`, `/assets/bulk-print-labels/`) and the generic `labels/select/…` and `labels/print/<template>/<id>/` routes are replaced by the print page above.
- Global search is faster on large inventories. The asset result table loads its relations in bulk instead of a few queries per hit, and migration `assets.0008_asset_search_trigram_indexes` adds trigram GIN indexes on the asset name, tag, serial number and notes. **Deployment requirement:** the migration creates the `pg_trgm` extension. It is trusted since PostgreSQL 13, so the application role needs only `CREATE` on the database; a least-privilege external database can create it beforehand with `CREATE EXTENSION IF NOT EXISTS pg_trgm;`. Building the indexes locks writes to the asset table while they are created, which takes seconds to minutes on very large asset tables; plan the upgrade window accordingly.
- The global `/bulk-delete/` endpoint applies the same model refusals as `/bulk-edit/`. Before, `/bulk-edit/` rejected roles and tenants while `/bulk-delete/` accepted them, so a bulk selection could reach models whose dedicated views carry lifecycle and protection handling that the generic archive path does not.

### Fixed
- Custody receipts now record the signer's IP address and browser when the holder accepts or declines. The fields were already shown in the JSON and PDF exports and the custody report, but signing never filled them.
- The custody signing page keeps a drawn signature when the window is resized or a mobile browser fires a resize while scrolling. Before, the pad was wiped but still counted as signed, so a blank image could be submitted. The pad also renders at the screen's pixel density, and Decline now asks for confirmation.
- A custody template without a target category now applies as the default for its scope. Before, checkout only looked for templates matching the asset's category, so a category-less template never produced a receipt. A category template in any scope still wins over a category-less one.
- Bulk edit and bulk delete work again on the shared catalogue lists: manufacturers, categories, status labels, asset roles, depreciation schedules, site groups, export and label templates, and asset types for bulk delete. Those toolbars posted to the global `/bulk-edit/` and `/bulk-delete/` endpoints, which answered 404 for every model without a tenant-scoped manager. One policy now decides both sides, so a list renders a bulk button only when the endpoint it posts to serves that model, and a model without a usable bulk action no longer shows a button at all: roles, custody receipts, tenant resource grants and user groups for bulk edit, and asset types for bulk edit because their rows are managed field by field. A test walks every model with a list route and fails when a model is neither served nor a recorded decision.
- Scanning a tag that several of your tenants use no longer opens one customer's asset silently: the global scanner lists the matches, and audit and scan-basket scans report the ambiguity. Asset tags are unique per tenant only.
- Printing from a non-asset page can no longer print the asset that happens to share the object's id.
- `ITAMBOX_BASE_URL` now reaches printed labels, as the installation guide described.
- The asset detail page no longer fails for staff when the asset has no asset type.

### Removed
- The Data Matrix barcode format, which never rendered (the barcode library has no Data Matrix writer, so such labels printed Code 128). Existing Data Matrix templates become QR; existing templates are bound to assets, the only type the former engine printed.
- The unused ZIP-of-PNGs label task.

### Security
- The custody receipt REST endpoint is read-only. It previously accepted create, update and delete, so a user with `change_custodyreceipt` could move an accepted receipt to another holder, and `add_custodyreceipt` could mint receipts that no checkout created. Responses no longer include the signing `token`, and now include `signature_provider`, `ip_address` and `user_agent`.
- The custody signing flow stores a signature only when it is a well-formed PNG data URI, and the receipt detail page shows a stored signature only after the same check. A receipt whose signature provider is not registered now shows an error instead of falling back to the local signature pad, and the template API rejects unknown provider names.
- Signing a custody receipt applies the same exact-identity rule as SCIM linking. A holder linked to a login can be signed for only by that login. An unlinked holder matches only the login whose username equals the holder's UPN, and by e-mail only when the holder has no UPN. A login already linked to another holder of the same tenant is refused. Before, a matching e-mail address alone was enough even when the UPNs differed, so a shared or recycled mailbox could accept custody for someone else.
- Custody receipts carry a keyed evidence seal. When the holder accepts or declines, the receipt stores a snapshot of what was attested: the asset tag, serial number and holder UPN as they were at the time, hashes of the EULA, disclaimer and signature, the client address and browser, and the decision time. The seal is an HMAC-SHA256 over that snapshot. Its key is derived with HKDF from `ITAMBOX_FIELD_ENCRYPTION_KEYS`, so the seal follows that keyring's rotation, and falls back to `SECRET_KEY` the same way field encryption does when the keyring is unset. The receipt detail page, the JSON and PDF exports and the receipt API report whether the seal verifies. The new `manage.py verify_custody_receipts` command checks every decided receipt. Before, `verification_hash` was a plain SHA-256 that anyone with database access could recompute after rewriting a receipt. Receipts decided before this change are reported as legacy. Keep a rotated-out key in the keyring for as long as receipts sealed with it must verify.
- Export and label templates stay superuser-only through the batch endpoints. Serving the shared catalogue would otherwise have opened a generic write path that only their dedicated edit and delete views keep closed, so both models now belong to the model-wide mutation policy that every generic write path consults.
- Creating a contact assignment requires `organization.add_contactassignment` on the target object and resolves the target through its tenant-scoped manager. Before, any authenticated member could attach a contact to another tenant's object, and the form disclosed the foreign target's name and URL.
- Creating a subscription assignment resolves the target through its tenant-scoped manager and checks `subscriptions.add_subscriptionassignment` against the target object. Before, a user holding the permission in one tenant could bind a global subscription to another tenant's object.
- Rendered Report Designer HTML is sanitized before preview, print download, PDF and scheduled e-mail, using the same element, attribute and URL allowlist as label templates, and the report sandbox now matches the export-template sandbox. Before, literal HTML in a stored template survived rendering, protected on the web path only by CSP and not protected at all in e-mail.

## [1.0.0-beta.6] - 2026-10-21

### Security
- Raised `pypdf` to `6.21.2` and `virtualenv` to `21.14.12` for advisories the vulnerability database published after `v1.0.0-beta.5`: four MEDIUM findings in the PDF library, which ships in the release image, and two HIGH findings in the virtualenv development tooling. Both stay inside the ranges `pyproject.toml` already declares, and the dependency security gate that had started failing on every pull request passes again.

## [1.0.0-beta.5] - 2026-10-20
### Compatibility
- **Breaking for upgrades:** the prerelease migration history is replaced by a named 1.0 baseline. Each app now ships `0001_baseline` followed by `0002_cross_app_relations` where relations cross apps, and the seed and database-guard migrations (`assets.0004_seed_reference_data`, `0005_core_vocabulary`, `0006_core_vocabulary_german_translations`, `0007_asset_type_identity_guard`, `extras.0003_definition_guards`). The `issue88_shard_*`, issue-numbered and auto-named migrations are gone, and a fresh install no longer runs the prerelease data conversions. Every baseline migration declares the prerelease identities it replaces, so a `v1.0.0-beta.5` database records the baseline without executing it and then applies only two idempotent clean-ups (`extras.0004_drop_legacy_column_default`, `users.0002_unique_constraint_names`). A fresh install and an upgraded database end in the same schema and the same migration-recorder state. The supported upgrade origin is `v1.0.0-beta.5`; a database from `v1.0.0-beta.4` or earlier must first be upgraded to beta.5, and `migration_baseline_preflight` rejects it. A plugin migration that names a first-party migration in its `dependencies` must be updated to the new names.

### Added
- Plugins can declare host-mounted REST resources using the Stable core model viewset bases and declare plugin-owned permission targets through `PluginConfig.permission_targets`. The host owns authentication, permission and schema defaults, rejects viewset overrides that bypass host authentication, permission checks or scoped list/detail handling, applies core tenant-scope rules after plugin queryset overrides and filter-backend processing, and includes declared targets in SSO role policy, Technician seed permissions and the tenant role matrix. Plugin GraphQL is query-only; writes use the host-owned REST surface.

### Changed
- **Breaking:** The bundled Compose `db` service now runs PostgreSQL 18, and its named volume is mounted at `/var/lib/postgresql` instead of `/var/lib/postgresql/data` because the 18 image keeps its cluster in `/var/lib/postgresql/18/docker`. An existing 16 data directory is not readable by the 18 image: replacing the image on a running stack starts an empty cluster beside the old files, so an existing installation has to move its data with a dump and restore or `pg_upgrade` before it switches. PostgreSQL 16 remains a tested compatibility version; 15 and older are no longer tested. Follow [the major-version database upgrade procedure](itambox/docs/operations/upgrades.md#major-version-database-upgrade-bundled-postgresql-16-to-18).
- The `requestedScope` argument of the GraphQL `assets` and `asset` queries is now optional and defaults to the scope of the current session; an explicit selector still overrides it and invalid selectors still fail with `INVALID_SCOPE`.
- GraphQL list and detail queries for accessories, consumables, kits, components and licenses now follow the session scope, so a tenant-group or all-accessible session returns the same objects as the REST API instead of only tenantless rows.
- Plugins are configured through `ITAMBOX_PLUGINS_CONFIG` (JSON keyed by plugin package) with per-key environment overrides `ITAMBOX_PLUGIN_<NAME>_<KEY>` for secrets, validated against the new `settings_schema` manifest attribute. `settings_schema` replaces `default_settings` and `required_settings`, which a plugin may no longer declare; unknown keys, missing required keys, wrong types and values outside `choices` abort startup with a message naming the plugin and the key, and keys flagged `secret` never appear in logs, diagnostics or errors. This includes the message of a startup error raised by plugin code and secret values of any length, including numbers.
- `migration_baseline_preflight` recognizes `v1.0.0-beta.5` (`supported-predecessor-beta5`) as the only predecessor state; the earlier pre-squash, transition-release and beta.3 states are removed. `scripts/migration_audit.py` now verifies that the `replaces` declarations on disk and the checked manifest agree, and the supported-upgrade qualification driver is `scripts/qualification/migrations/run-supported-upgrade.sh`.
- The detail tabs and the card-header tabs (object lists, import, user profile) stay on one row and scroll horizontally instead of wrapping into up to three rows on narrow screens. The overflowing edge fades and a chevron marks the direction; the active tab is scrolled into view, and the bar joins the tab order exactly while it can scroll. The native scrollbar stays hidden because it reserves height and would lift the active tab's underline off the card border.

### Security
- The user detail, edit and delete pages now enforce the workspace tenant boundary. A non-superuser reaches only users who hold a membership in a tenant of their current workspace scope, exactly as the user list already did, and the permission is evaluated in a tenant the target user is actually a member of rather than in the actor's own tenant; a pk outside the scope answers 404. A password on an existing account is a global credential and is now restricted to superusers, like the staff, superuser and login-capability flags next to it, so it can no longer be reset through that page by a tenant-scoped role; creating a new account keeps its provisioning password.
- Raised the dependency floors that carried open advisories: `Pillow` to `>=13.0.0,<14.0` (was `>=12.3.0,<13.0`; nine advisories across fourteen alerts, including critical ones), `certifi` to `2026.10.19` and, through `@graphiql/react`, `markdown-it` to `14.3.3` in the browser bundle. The Pillow floor is a deployment requirement: an existing installation has to reinstall its Python dependencies before it starts.

### Fixed
- The bulk check-in, bulk check-out and bulk disposal entries are now offered where the scan pages actually accept them. In the all-accessible scope the mobile action bar offers them when at least one accessible tenant grants the permission, and the docked bulk-action toolbar offers them only to a user who holds it, instead of unconditionally; a concrete tenant scope still answers to that tenant's permission (issue #907).
- Saving a different interface language on the user preferences page now reloads the whole page, so the sidebar, topbar, messages and page title are rendered in the new language immediately instead of staying in the previous one until the next manual reload (issue #909). A save that keeps the language keeps the in-place behaviour.
- The dashboard Change Log widget's **Hide Internal Event Entries** option now hides the entries it promises to hide: background job bookkeeping (`core.job` changes) and system-generated changes with no acting user, next to the legacy `extras.event` exclusion. The option composes with the widget's action and object-type filters instead of replacing them, its help text states what it hides, and an installation that turns it off keeps the unfiltered feed (issue #913).
- The global search page's "Object types" field lists the searchable models again, one entry per registered search index, so a search can be narrowed to a model type from the UI. The choices are read from the live search registry when the form is built instead of being captured at import time, before the per-app search indexes had registered (issue #919).
- Unread notifications stay readable in the dark theme. An unread entry now marks itself with a theme-aware surface and a leading accent instead of a light-only tint plus a pinned dark subject colour, which had painted the subject dark-on-dark (1.1:1 measured) while read entries stayed legible; the membership, role and user-group detail pages also render their value headings in the body text colour instead of a fixed dark one (issue #921).
- The sidebar's **Bulk Actions** group offers **Bulk Check-out** and **Bulk Check-in** again in the all-accessible ("All tenants") scope. The group gated them on an objectless `assets.change_asset` check, which that scope refuses because it has no tenant anchor, so only **Bulk Disposal** appeared even though the scan pages accept those actions with a target tenant the actor holds the permission in; the group now uses the same scope-aware decision as the scan views, the mobile action bar and the bulk-action toolbar (issue #923).
- Resource grants link their usage page through the standard breadcrumb help button instead of a second, page-local **Docs** button. The list, revoke and expiry-run views declare `document_path = "usage/resource-grants"`, so the one help entry point every page already renders points at that page, and the two templates that existed only to add the extra button are gone (issue #925).
- The detail tab bar keeps every label visible on desktop again. A rule that collapses an inactive tab to its icon applied at every viewport width and overrode `d-xl-inline`, so the Subscriptions tab (and the other generic tabs) showed a bare icon next to model tabs that carry their label; the compact behaviour now applies below the `xl` breakpoint only (issue #927).
- The camera scanner decodes EAN and UPC again in Firefox. The reader preferred the browser's native `BarcodeDetector` whenever it was present and the library never falls back on its own, while Firefox's detector answers QR codes but drops the 1D symbologies, so every 1D frame decoded to nothing; the native detector is now only used when it reports the full set the scanner promises (QR plus the 1D codes), and the bundled decoder handles the rest (issue #931).
- The theme preference moved from the header into the user menu, where Auto / Dark / Light are one segmented control backed by a labelled radio group instead of two sun/moon buttons you had to cycle through. The workspace switcher now sits in the mobile header as a single briefcase button that opens the tenant list, so the drawer no longer carries a second switcher at its foot (issue #929).
- The user menu no longer prints an internal template comment as dropdown text, and the stylesheet and bundle carry a build stamp in their URL: the comment was a `{# … #}` wrapped over two lines, which Django only supports single-line, and `?v={{ settings.VERSION }}` never changed between redeploys of the same release, so browsers kept the previous CSS and the theme switch rendered unstyled (issue #935).
- Webhooks and event rules no longer announce themselves as Beta. The capability registry declares `automation.webhooks` stable and owns both surfaces, but the two list views still set the deprecated app-level flag, which rendered the generic "This module is in Beta" banner (issue #933).
- The theme switch is icon-only. The option name stays in the DOM as visually hidden text, so each radio keeps its accessible name while the three segments keep equal widths; with a visible label the active segment grew past its third of the track and the sliding thumb no longer covered it.
- Documentation, issue templates, contributor guidance and the in-product footer link point at `itambox-community` after the repository moved; the README badge and the stated database requirement now say PostgreSQL 16 or newer, matching the compatibility note of this release. The development settings no longer allow a private LAN host.
- The theme switch now marks the active option in both shells. Both renders shared a single radio-group name, so checking the mobile copy silently unchecked the topbar copy: the thumb stayed on the first segment, the active label never appeared and its icon kept the body colour, which read as a dark icon on the violet fill in light mode. Each shell now owns its own group (`theme-preference-<scope>`) and the control sync matches the scoped names by prefix.

## [1.0.0-beta.4] - 2026-10-13

### Added
- `manage.py operational_health` reports worker, scheduler, queue, cache, stuck-job and failure health with `--json` and `--check` (issue #587). Thresholds are configurable through the new optional `ITAMBOX_HEALTH_*` settings. `/health/` keeps its database-only readiness contract, now pinned by tests. Read-only; no migrations.
- `manage.py export_catalogue_schema` writes the JSON Schema (2020-12) of a community catalogue asset type, derived from the core specification vocabulary: flat model fields, `category` limited to the vocabulary categories, and a `specs` map limited to vocabulary keys with quantities in their vocabulary unit (for example `57 Wh`). The generated file is committed next to the generator and a drift test keeps it equal to the vocabulary (issue #769). The community catalogue repository [`itambox-community/type-library`](https://github.com/itambox-community/type-library) keeps a byte-identical copy and validates every model file against it (issue #771).
- The generic bulk import (preview, confirm, background job) imports catalogue asset types in that format (issue #770): each row's `specs` mapping is validated with the same rules as the generated schema before any job runs, `category` and `asset_role` are referenced by slug, a missing manufacturer is created only for an actor who may add manufacturers, rows are created through the canonical `create_asset_type` command, and an existing type is skipped and reported, never updated.
- The asset overview shows a compact **Recent activity** card with the five newest timeline events and a link to the full timeline (issue #645).

### Changed
- GraphQL schema introspection (`__schema`, `__type`) is now charged a flat cost of 50 per introspection root field by the fan-out complexity budget instead of per selected field, so the bundled GraphiQL loads its schema (docs explorer, autocomplete) instead of failing with `Query exceeds the maximum complexity of 2000.` (issue #813). Data selections keep the unchanged budget (max complexity 2000, fan-out 10), aliased repetition of introspection still exhausts it, and the token, alias and depth limits are unchanged.
- **Breaking:** The in-app Type Library is removed (issue #768). The **Type Libraries** navigation entry, the `/assets/type-libraries/` pages (list, import, detail, export) and the REST endpoints `POST /api/assets/type-libraries/preview/`, `/apply/` and `/export/` are gone and answer 404; library import, release history, reconciliation, snapshots and forks no longer exist. The read-only Library origin is no longer published: the `library` property of the REST Asset Type representation and the GraphQL `AssetType.library` field with its `LibraryOrigin` type are removed, and specification commands no longer lock library rows (the catalogue lock and the owner row lock are unchanged). The core vocabulary document drops its release envelope (`kind`, `library`) in favour of a plain `version` and `label`; its fields, fieldsets, choices and categories are unchanged. Reusable Asset Type models move to the community catalogue: one YAML file per model, imported through the regular bulk import (epic #772). The specification model is unchanged: managed core fieldsets, quantity kinds and units, ordered specifications with history and the core vocabulary keep working as before. The Asset Type columns `lifecycle`, `deprecated_at` and `replaced_by` existed only for the Library and are removed with it (they were neither shown nor filterable), and the `extras.manage_specification_library` permission and the Library model permissions are retired: the upgrade removes them from the permission table and from roles that carried them. No data migration is needed; Library tables are dropped empty.
- **Breaking:** Repair episodes are replaced by the repair maintenance itself (issue #644). The `RepairEpisode` model, its `/assets/episodes/` routes, its navigation entry, its form fields, its generic CSV export declaration and its permissions are removed; a repair is an ordinary `AssetMaintenance` of type *repair*, and that record anchors the whole story. Recording a repair can issue a loaner in the same submission: the loaner is checked out to the asset's current holder as a loan bound to that maintenance, with the due date defaulting to the expected completion, and the submission fails closed (writing nothing) when the unit is unavailable, belongs to another tenant, or the asset has no holder. Completing the repair offers *Returned* (the loaner is checked back in and the repaired unit is checked out to the same holder), *Replace permanently* (the loan stays with the holder as a regular assignment, optionally starting the disposal of the original unit in the same step, linked to the repair) or *Do nothing*; each reuses the existing checkout, check-in and disposal operations and their permissions, and an action the actor may not perform is not offered. `AssetAssignment` and `AssetDisposal` gain an optional `maintenance` link and the `episode` fields on maintenance, reservation and disposal are gone. The asset timeline groups records by repair maintenance and lists assignments and loans as events, and **Log repair** on the Timeline tab opens the maintenance quick-add with the repair type preselected. Upgrade: the migration maps every beta-era episode - a linked disposal moves to the episode's single repair maintenance, a linked stand-in becomes that repair's loan, and anything that cannot be mapped unambiguously (no or several repair maintenances, a reservation link, the episode notes, a substitute without a matching loan) is appended to the maintenance notes or written as a journal entry on the asset - reports the count per outcome, and leaves records that cannot be anchored standing and unlinked rather than dropping them.

- **Breaking:** GraphQL is read-only. All Graphene write mutations (assets, inventory, licenses, software, subscriptions and asset specifications, 54 in total) and their input types were removed, and the built-in schema publishes no mutation root. Writes are REST-only. Migration for API consumers: use the existing REST resources for assets, inventory, licenses, software and subscriptions (including the subscription lifecycle and assignment actions); asset-type composition and category defaults through the `asset-types` actions (`composition-preview`, `create-preview`, `apply-category-defaults-preview`); and the new `custom-field-choice-sets` and `custom-field-choices` resources, whose writes (like custom field and fieldset writes) now run through the definition commands with `If-Match` resource revisions. Money values are decimal strings or numbers on REST, which also resolves the former `createAsset(purchaseCost: 19.99)` Decimal failure (issue #612).

- The read-only GraphQL API moved from Graphene to Strawberry: `graphene` and `graphene-django` are removed and pinned to `strawberry-graphql` 0.328.x with `strawberry-graphql-django` 0.92.x (issue #613). The published schema keeps the previous contract unchanged — same `/graphql/` route, token authentication, locally bundled GraphiQL, introspection for authenticated users, and the same 24 root query fields with the same types, fields, argument names, and nullability. Four documented differences accompany the port: a plugin's `graphql_schema` now expects Strawberry `Query`/`Mutation` types instead of Graphene `ObjectType`s (the plugin API version stays 1.0, and a Graphene contribution is rejected and logged as a plugin failure instead of aborting core startup); the `Date`, `DateTime`, and `Decimal` scalar descriptions are reworded with unchanged wire behavior (`Date`/`Decimal` remain string scalars, `DateTime` stays ISO-8601); object types list their declared relations before the model fields and optional arguments print with an explicit null default (`after: Cursor = null`), leaving the type, field, and argument sets unchanged; and the former 500-field-selection cap is replaced by Strawberry's built-in `MaxTokensLimiter` (2000 tokens) and `MaxAliasesLimiter` (50) alongside `QueryDepthLimiter` (10) and the unchanged fan-out complexity budget (max complexity 2000, fan-out 10), while operations rejected before execution still answer HTTP 400 without a `data` member. `assets/tests/test_graphql_schema_snapshot.py` now pins the published SDL (fixture `itambox/assets/tests/data/graphql_schema_text.graphql`) together with the root-field contract.

- Generic CSV/YAML/template export is now explicit opt-in and scope-safe (issue #585). Every installed model carries a reviewed data-transfer declaration; an undeclared or denied model answers 404 on every generic export path (CSV, YAML, template render, `all`, `filtered` and `pk=` scopes) instead of being exportable by default. Each exportable model declares the scoping the export must apply (tenant-scoped manager, shared reference data, container scoping via `visible_to_containers`, or owner-scoped personal rows), and the route requires the model's dedicated `export_<model>` permission in addition to `view_<model>` wherever one is declared, so the generic surface is never weaker than a dedicated export. `compliance.CustodyReceipt` and the other confirmed or same-pattern surfaces (custody signing sessions and handoff deliveries, `compliance.AssetAudit`, attachments, `core.Job`, `core.RecycleBin`, personal dashboards/bookmarks, saved filters, webhook endpoints and deliveries, sessions, tokens, permissions, OTP devices and background-task tables) fail closed; their dedicated surfaces remain authoritative. Export templates bound to a denied model are hidden from the content-type picker and answer 404 rather than downloading an empty or over-broad file. `export_scope=all` now documents and implements "every row the requester may see under their declared scope", never every row in the database.

- `reconcile_procurement_legacy` reports pre-upgrade fulfilment pledges (requests that a partial receipt approved while delivered quantities were still untracked, with a blank `qty_received`); it classifies each pledge individually: candidates are pledges on partially received non-serialised lines whose own allocation exceeds the line's recorded received quantity, while completed records (assigned asset or fully received line) stay untouched and pledges the received units could cover in full, lines without receipt, and serialised lines without an asset require explicit operator review - `--apply` only softly closes the candidates without rewriting any recorded quantity, stock, or approval state; the affected units can be re-requested (issue #569).

- Tenant SCIM `DELETE` now unlinks the user's active AssetHolder instead of soft-deleting it, preserving the holder detail page, offboarding report, assignments, and other obligations. Tenant create/update use the shared exact-identity holder policy, which rejects email-only matches when UPNs differ and does not overwrite an existing holder's profile; provider SCIM remains membership-only (issue #608).
- Bulk import is now an allowlist. Only models with a declared, curated import form are importable (assets, asset types, manufacturers, accessories, consumables, licenses, locations, asset holders, subscriptions); every other model, including assignments, custody receipts, and signing sessions, answers 404 on the import route instead of being written through reflection. Updating existing rows through import is now restricted: the `id` column is ignored, a row updates an existing record only through a declared natural key (asset `asset_tag`, manufacturer `name`, asset holder `upn`), and only for an actor holding `change` permission on that record; add-only roles can no longer rewrite existing rows. Required foreign-key columns no longer fail every create (issue #605).
- Removed the legacy CSV shape and grandfathered marker from Report Templates. Live templates still using that shape must be resolved before upgrade or the migration refuses with every affected name and PK; custom HTML remains sandboxed, and reverse is refused in favor of restore-first rollback (issue #586).
- The production Compose `db` and `valkey` services now use reviewed multi-platform index digests alongside their readable tags. This prevents upstream tag movement from changing bundled service images and extends reproducible pinning to build and CI images; operators using managed PostgreSQL or Valkey can use the documented Compose override (issue #582).
- **SCIM Provisioning** is promoted from **Beta** to **Stable**: both mounts are always available, the published capability carries no activation probe and no limitations, and the supported SCIM 2.0 subset (endpoints, operations, PATCH paths, filter grammar, error envelopes, and `ServiceProviderConfig`) is frozen for tenant- and provider-scoped mounts (issue #571). Nothing provisions automatically — provisioning still requires an operator-minted, scope-bound, write-enabled token and an identity provider that deliberately calls the mounts, and least-privilege behavior is unchanged. The tenant mount now shares the provider mount's strict request parser: unsupported PATCH operations and paths answer SCIM `400` errors instead of being silently ignored, bracketed `emails[type eq "work"].value` paths are applied, and a rename onto an existing username answers `409` with `scimType: uniqueness` instead of a server error. Deactivate, reactivate, deprovision, and reprovision are frozen as one lifecycle: inactive resources stay addressable and reactivatable on both mounts, and a re-provisioning `POST` restores login without a manual account edit. No schema migration accompanies the promotion; existing `scim_id` / `external_id` mappings, memberships, group rows, and tokens are preserved.
- **Asset Request Procurement Seam** is promoted from **Beta** to **Stable** and becomes always available: manual procurement no longer depends on the optional `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS` setting, which keeps governing automatic approval only. The published capability carries no activation probe and no limitations (issue #569).
- **Webhooks and Event Rules** is promoted from **Beta** to **Stable**: the capability is always available, carries no activation probe, and its envelope contract is graded Stable. Nothing about delivery timing changes — nothing is ever sent until an administrator deliberately creates and enables a webhook endpoint and an event rule; an endpoint alone activates nothing. The published event vocabulary now matches the emitted one: `create`, `update`, `delete`, `restore`, `checkout`, `checkin` (the previously published three-value `core.EventActionChoices` enum was a stale legacy artifact); the vocabulary stays open for additive values in minor releases. The minimal `data` metadata (`app_label`, `model_name`) is stated as the explicit V1 promise — no object snapshot is promised and consumers must tolerate additional members. HMAC signing (`X-Hub-Signature-256`), the reduced Slack/Teams payload guarantees, tenant scoping, SSRF protection, and delivery-history permissions are unchanged. No schema migration accompanies the promotion; existing endpoints, rules, and delivery history are preserved (issue #566).
- Webhook deliveries now retry HTTP **429** responses within the configured retry budget instead of failing terminally, and honor a valid `Retry-After` header (delta-seconds or HTTP-date, capped at 300 seconds, with `0` meaning an immediately due retry) when scheduling the next attempt; absent or invalid headers fall back to the endpoint's normal backoff policy. Pending rate-limited attempts are recorded with the `integration.rate_limited` error class. Redirect (**3xx**) responses are never followed and are recorded as terminal non-deliveries instead of successes, and test sends keep the reserved `event` value `test` while carrying the same minimal `data` metadata as event deliveries (issue #566).
- Promoted the Report Designer from Beta to Stable and made it always available. Its V1 contract for report type, included columns, filters, and grouping is frozen; migrated grandfathered templates keep rendering and are editable through the supported upgrade path (issue #565).
- Removed `ITAMBOX_FEATURE_REPORT_DESIGNER` and its historical alias `ITAMBOX_REPORT_DESIGNER_ENABLED`; designer routes and downloads no longer require an activation flag (issue #565).
- Upgrading a deployment that ran the designer disabled (flag unset or false) pauses registered, active, non-grandfathered schedules that were being skipped: the one-time transition removes their django-q row and keeps every row and its delivery history, and delivery resumes only after an explicit re-enable in **Extras → Scheduled Reports** — so removing the flag cannot silently resume suppressed outbound delivery. Keep `ITAMBOX_FEATURE_REPORT_DESIGNER` in place through the first upgraded start; the transition reads it once and ignores it afterwards (issue #565).
- The **Reporting** menu group no longer carries the Beta badge; with Scheduled Reports also promoted in this release (below), no reporting surface carries a Beta badge anymore (issues #565, #570).
- Report compilation is capped at 500 rows per provider (per catalogue for Hardware Inventory) and discloses capped windows or sample output in rendered files, scheduled mail, and download headers. Machine-format exports remain free of in-file disclosure rows and cover the compiled window; requesting `machine_csv` without machine-export support returns HTTP 400 (issue #565).
- **Alert Rules and Channels** is promoted from **Beta** to **Stable**: the capability is always available, carries no activation probe, and its V1 contract is frozen — six alert types with the documented threshold semantics, daily state-based evaluation, renotification intervals, muting, auto-resolution, and the single-attempt best-effort delivery policy. Stable availability changes nothing about notifications: no alert rule or channel is ever created or enabled automatically, and nothing is delivered until an administrator deliberately creates an active rule with attached, enabled channels. The two former Beta limitations — evaluation is daily rather than continuous, and channel delivery failures are logged rather than retried — are restated as steady-state V1 behavior in the operator guide. No schema migration accompanies the promotion; existing rules, channels, alert history, and delivery state are preserved (issue #567).
- Alert channel delivery now honors the channel **Enabled** flag and the rule's channel scope: a disabled channel is never contacted, and if every attached channel is disabled the alert records an explicit reason with outcome `none` instead of a silently successful delivery. Rules reject channel attachments outside their own scope at the form and API boundaries (a tenant rule accepts only its own tenant's channels; a platform-wide rule only platform-wide channels), and dispatch ignores out-of-scope attachments so a misconfigured row cannot deliver across scopes. The dispatch claim is atomic and leased (15 minutes), so parallel evaluations planning a dispatch for the same alert state deliver exactly once, an in-flight attempt is never re-dispatched by a parallel evaluation, a crashed claim is still recovered after the lease expires, and completion metadata is fenced to the owning delivery id; the alert rule form's channel choices are scoped to the channels the actor can reach. The read-only alert REST endpoints and the delivery-outcome filter are unchanged, and the alert-type vocabulary stays open for additive values in minor releases (issue #567).
- **Scheduled Reports** is promoted from **Beta** to **Stable**: the capability is always available, carries no activation probe, and the V1 scheduling contract is frozen. Supported frequencies are once, hourly, daily, weekly, biweekly, monthly, quarterly, yearly, and custom cron with save-time cron validation. Cadence math runs in the deployment's cluster time zone and preserves the local wall-clock time of daily, weekly, monthly, and quarterly cadences across daylight-saving changes; monthly, quarterly, and yearly steps clamp to month ends. After worker downtime, each scheduling pass replays the oldest missed occurrence once before advancing the cadence, the list shows the next run per schedule, cadence edits re-anchor the next run while metadata-only edits keep it, and deactivating removes the background row while reactivating re-registers it. Stable availability activates nothing: no schedule row is created, no next run is rewritten, and schedules that the #565 transition paused stay paused until an operator re-enables them (issue #570).
- Scheduled-report fires are now claimed per exact occurrence time before any work: a broker redelivery, a duplicated queue entry, or a worker restart is a recorded no-op, and an out-of-order replay (a newer occurrence accepted first, as parallel workers can produce) never discards an older, still-unaccepted one. Each run records generation, archive, and per-channel delivery outcomes separately: the archive row carries a per-target delivery ledger (email aggregate plus one entry per notification channel) and a delivery status (`none`, `success`, `partial`, `failed`), the schedule's last status distinguishes `success`, `partial`, and `failed`, and a new **Retry delivery** action re-attempts exactly the targets recorded as failed, replays the recorded original recipients, email subject/body, and notification payloads even if the schedule was edited since, re-validates the archived run's generation scope against the standing approval, is refused while the schedule is inactive, binds to the newest run's own archive (a run that retained no archive is refused instead of redelivering an older report), and serializes parallel attempts with an exclusive, self-expiring claim whose fan-out renews it before every target, aborts once it was lost, and keeps outbound attempts bounded so overlap is limited to a single in-flight send. A file-write failure during archival marks the created archive failed instead of leaving it running, and a failed generation attempts no delivery at all. Schedule-level summary writes are fenced to the newest started run, so an older overlapping occurrence can never overwrite a newer run's status or retry binding: the shared start marker advances atomically and only forward, so even a delayed older occurrence persisting its start after a newer one keeps running for its own archive and ledger yet can never reclaim the fence; a retry completion is fenced to its archive still being the newest binding (issue #570).
- The scheduled-reports upgrade carries a non-destructive transition: every registered report schedule row gains the fire-identity task keyword so redelivery is a no-op from the first fire after the upgrade, duplicate registration rows for one schedule are collapsed onto the row the schedule references (falling back to the oldest), with references to a removed duplicate re-pointed, archive rows gain the delivery-ledger columns, each schedule's newest accepted occurrence is registered as a fire record so idempotency stays exact-match per occurrence across the upgrade, and the archive gains the generation-scope snapshot plus the retry-claim columns, and each schedule gains the retry binding that ties **Retry delivery** to the newest run's own archive (pre-promotion rows stay unbound so the action is unavailable until the next completed run; old failures are recovered with **Run now**). Activation state, next-run values, approvals, archives, and other schedules are preserved; the migrations reverse cleanly (the keyword is cleared again because a downgraded task signature does not accept it), and collapsed duplicates are not resurrected (issue #570).

- Deleting an asset holder is now a coordinated archive instead of a single-row soft delete: it refuses while any open obligation exists (active asset assignments, open accessory, component and consumable checkouts, held license seats, open asset requests, live reservations and pending custody signing sessions) and reports what is blocking, clears the holder's user link and ends the subscriptions covering the holder, and leaves closed assignments, custody receipts and journal entries untouched. The same service serves the holder delete form, bulk delete and the REST API, replacing a view-level guard that only inspected asset assignments, so an active assignment can no longer be left pointing at an archived holder. Recycled holders restore through the same service, which revalidates the `(tenant, upn)` unique slot and reports the conflict instead of failing with a server error (issues #608, #619).

- Deleting a location is now a coordinated archive instead of a single-row soft delete (issue #619). It refuses, with nothing written, while live assets, active asset assignments, open inventory checkouts, stock rows with remaining quantity, live child locations or open purchase orders still depend on the location; empty stock rows are archived with it and a restore brings back exactly the rows that archive moved. Open asset requests and open audit sessions are detached from the location, subscriptions covering it are ended, and closed requests, finished audits, audit results and journal entries are kept. Schema: `ComponentStock`, `AccessoryStock` and `ConsumableStock` gain a leaf `deleted_at` with an archive-operation marker and their location uniqueness constraints become active-rows-only; existing rows are preserved with no backfill.
- Deleting a kit or a subscription is now a coordinated archive instead of a single-row soft delete (issue #619). Archiving a kit archives its items with it - the generic cascade destroyed them, so a recycled kit came back without its definition - and archiving a subscription archives the assignments that say who it covers and unlinks every license that names it as its funding agreement, each touched row with its own audited change. Journal entries, attachments and the detached licenses keep their history, and a kit item or subscription assignment deleted on its own is never resurrected by a restore. The same services serve the kit/subscription delete form, the subscription bulk delete and the REST API, and the recycle bin restores through them: a restore revalidates the active name/slug unique slot and the active assignment target and reports the conflict instead of failing with a server error. Schema: `KitItem` and `SubscriptionAssignment` gain a leaf `deleted_at` with an archive-operation marker, the kit list counts live items only, and the assignment uniqueness constraint becomes active-rows-only; existing rows are preserved with no backfill. Soft-deleting an object that a subscription assignment covers (an asset, holder, location, accessory, component or consumable) now archives that assignment with it instead of physically destroying it, matching the leaf flag the assignment carries.
- Deleting an asset is now a coordinated archive instead of a single-row soft delete (issue #619). It refuses, with nothing written, while the asset has an active assignment (as the assigned asset or as an assignment target), open maintenance, a live reservation, a held license seat, or an open accessory, component or consumable checkout. Open requests are cancelled, subscriptions are ended and the asset leaves its contracts; closed assignments, finished maintenance, warranties, finished reservations and installed-software records are archived with the asset, and a restore brings back exactly the rows that operation archived. Disposal evidence is kept. The upgrade adds an archive-operation marker to those history tables and a soft-delete column to installed software; existing rows are unchanged.
- Deleting a tenant is now a coordinated archive instead of a single-row soft delete (issue #619). It refuses, with nothing written, while live business records or live child tenants still belong to the tenant. Roles, user groups, event rules, webhook endpoints, report templates, notification channels, alert rules, saved filters and asset tag sequences are archived with it and a restore brings back exactly the rows that operation archived. Resource grants to or from the tenant are revoked and a restore does not re-grant them; memberships and tokens are kept and inert while the tenant is archived. Schema: those configuration tables gain an archive-operation marker; existing rows are unchanged.
- Purchase orders, licenses, and accessories, components and consumables are archived through per-aggregate services as well (issue #619). A purchase order refuses while a line still carries a live fulfilment link, archives its lines and detaches linked contracts; a license refuses while a seat is held or a live kit item lists it; an inventory item refuses while it has open assignments, stock with quantity, or a live kit item, archives its empty stock rows with it and cancels its open asset requests. Restores bring back exactly what the operation archived. The generic soft-delete cascade is gone: archive handlers carry the cascade semantics, and a new system check (`core.E004`) requires every soft-deletable model with child relations to be a registered archive root or a declared leaf. Plugins that define soft-deletable models with children must register an archive handler or declare the model as a leaf.
- Asset issuance eligibility is one rule shared by checkout, bulk scan, request fulfilment, kits, licenses and subscriptions (issue #610). **Deployed** is the checkout/check-in lifecycle status: an active assignment requires it, and pending, approved and procurement-stage requests all count as open for duplicate detection.
- System-initiated writes carry an audit identity (issue #614): every mutating management command (`bind_oidc_identity`, `import_snipeit`, `prune_changelog`, `purge_deleted`, `reconcile_procurement_legacy`, `restore_resource_grant`, `rotate_encryption_keys`, `run_jobs`, `seed_data`, `sync_intune`, `sync_tenant_ldap`) runs inside an actorless system execution context, so its changes appear in the change log instead of being dropped. A change-logged save without any execution context now raises in development and test runs and is logged at `WARNING` in production.
- Event rows are recorded only when an enabled, live, actionable event rule exists for the model, the object's tenant (or a global rule) and the action (issue #621). Saves without a matching rule no longer write an `Event` row or take the rule lock; the webhook envelope and delivery contract are unchanged.
- Tenant scoping of forms, filter forms and admin forms is declared explicitly (issues #584, #618): the global runtime patches of Django's `ModelChoiceField.queryset` and `BaseForm.__init__` are removed, and core forms use `TenantScopedFormMixin`, the tenant-scoped field classes and `TenantScopedFilterSetMixin`. Plugin forms that relied on the implicit patch must adopt these abstractions to keep their choice lists scoped.

### Fixed

- Custody receipts are now bound to the custody period they evidence: signing refuses a receipt whose period has ended with `custody_superseded` (HTTP 410), and checking in or reassigning an asset closes the holder's still-pending receipts as the new terminal state `superseded` instead of leaving them signable forever. Accepted and declined receipts are never rewritten, open signing sessions of a closed period are canceled, and a new nullable `CustodyReceipt.assignment` link records the evidenced period, backfilled where unambiguous and left empty where the history does not identify one. Holders who are not members of the asset's tenant can sign again: acceptance no longer rewrites the asset row through a save that re-runs tag allocation and tenant-scoped validation (issue #607).
- Partial purchase-order receipts no longer approve every linked request at once: a receipt attributes the delivered quantity per fulfilment link, serialised request units receive exactly one asset per delivered unit and are approved only on full delivery, genuinely quantity-bearing requests (components, accessories, consumables) are approved only once their full reserved quantity has arrived, attribution follows the oldest open request on the line, and surplus units beyond the reserved demand stay as free stock. Cancelling a request closes its still-unreceived fulfilment links while the delivered quantity stays on record and the purchase-order line is left untouched; requests for multiple serialised units can no longer be linked to a purchase order and must be split into request units first. One schema migration adds the per-link received quantity (`FulfillmentLink.qty_received`), blank on links that predate it; those keep their reservation and complete on their next full receipt, so no historical quantities are invented (issue #569).
- Partial-receipt submissions carry a receipt-state snapshot: every receipt states the recorded quantities it was prepared against, and a submission whose lines have moved on (a retry, double-click, replay, or parallel duplicate of the same operation) is refused before anything mutates instead of silently booking additional stock. The receive form binds the snapshot into each rendered form so every submission carries its own copy (a later render, another tab, or another order never re-validates an already-issued submission), and a freshly rendered form can be submitted against the current state; the REST receive action requires the matching `expected_received` field next to `line_quantities` (issue #569).
- Bulk import accepts rows without a slug column: the slug is generated before validation for auto-slug models (issue #766) and for the Manufacturer and Location import forms, which advertise an optional slug (issue #784); generated slugs are bounded to the field length including collision suffixes, while an overlong supplied slug is still rejected (issue #786).
- Malformed CSV rows with extra cells and YAML documents with non-mapping list items report indexed validation errors in the preview instead of a server error; an invalid preview stores no rows and enqueues no job (issue #785).
- Active `Consumable`, `Accessory` and `Component` uniqueness is scoped per tenant on `(tenant, manufacturer, name)`, with a separate global uniqueness for tenantless catalogue rows, so a tenant can stock a product another tenant already holds; a same-tenant duplicate is reported as a form error (issues #767, #783).
- Checkout ignores soft-deleted reservations (issue #718), and the reservation guard now applies to every checkout target: a live reservation for another holder blocks checkouts to locations and asset targets as well, and a reservation without a holder blocks every target (issue #609).
- Purchase-order transitions are serialised on the order row against one transition table: a cancellation can no longer land after a receipt, cancelling locks lines, fulfilment links and requests in a fixed order, and reopening no longer duplicates demand (issue #606).
- Repair loaner issuance and completion lock the repair maintenance, so competing requests cannot create two open loans or repeat a hand-back; a partial unique constraint enforces one open loan per maintenance (issue #727). The repair-episode migration maps only genuine loans (`is_loan`) onto the repair maintenance; ordinary overlapping assignments are left untouched and explained in the maintenance notes (issue #728).
- Reducing a license's seat count re-validates capacity under the license row lock on every save path, so a concurrent checkout can no longer leave more active seats than the license holds (issue #720).
- Missed subscription renewal reminders are recovered after a worker outage: per-cycle reminder progress is persisted, only the closest applicable tier is sent with the actual days remaining, and a changed renewal date starts a new cycle (issue #725).
- Archived asset tag sequences are ignored for resolution, preview and global-default selection, and an archive that wins the allocation race makes the allocator retry on a live sequence (issue #719).
- Depreciation never values an asset before its purchase or in-service date (issue #724); audit cadences use calendar months with month-end clamping in the asset model, list filter and audit alerts (issue #731).
- Multi-year report spend is normalised by the recorded subscription term and by the whole-month contract duration; a cost whose term cannot be established is omitted instead of assuming three years (issue #714).
- The installed-software API returns results under tenant-group, all-accessible and unanchored superuser scopes again (issue #716).
- Filter-form choice lists are scoped under tenant-group and all-accessible scopes again, and the admin form hook is wired (issue #584).
- Forms are submitted once while a request is pending (repeated Enter or clicks no longer queue duplicate HTMX requests, issue #722); declining to leave a dirty form keeps the current history entry (issue #726); report-template editors keep unsaved column order across unrelated HTMX swaps (issue #732); malformed `?tab=` values fall back to the default tab instead of raising a selector error (issue #734).
- The PWA service worker precaches the same release-versioned CSS and JavaScript URLs the pages load, and the cache name follows the release version so an upgrade retires the previous cache (issue #723).
- Asset hardware surfaces (modification tiles, support text, bulk-receive header, fallback badges) follow the dark theme (issue #659).

### Security

- Report provider domain permissions are now enforced at one central compile boundary for preview, download, and scheduled runs. Every declared permission is required for every tenant in the effective scope, including all three inventory permissions for Hardware Inventory; missing or unresolved authorization fails closed. Aggregate scopes resolve the same effective tenant set the scoped querysets read: the accessible set under "All accessible tenants", the reachable tenants of the active tenant group; only a truly global (unscoped) context is evaluated against every live tenant. Interactive preview and download denials return HTTP 403, while scheduled denials record `terminal: report.permission_denied` and create no archive or delivery. **Run now** always evaluates the invoking user for single-tenant and broad schedules alike, against both the persisted scope's tenant reach and the provider's declared domain permissions; only an unattended broad run evaluates the recorded scope approver. Unattended single-tenant schedules require explicit system authorization, and active superusers pass. This deliberately denies principals who previously had template or schedule access without permission to read the report data (issue #581).
- Pinned report scopes are authorized at compile time: one pinned tenant must be within the actor's reach, and multi-tenant scopes require `reports.view_cross_tenant_reports` for every pinned tenant. Unauthorized preview or download returns HTTP 403; scheduled generation is denied and is not delivered (issue #565).
- Cross-tenant report compilation runs under an explicit authorized scope: the ambient request tenant no longer truncates a pinned constellation before its authorized filter applies, so a single pinned tenant compiles exactly that tenant and an authorized multi-tenant aggregation compiles every pinned tenant; unauthorized constellations still fail closed before any provider runs (issue #565).
- A partially soft-deleted pinned constellation fails closed (HTTP 403) instead of silently compiling a reduced tenant population (issue #565).
- Alert deliveries can no longer cross tenant or platform scopes: dispatch consults only channels inside the rule's own scope, out-of-scope channel attachments are rejected at the form and API write boundaries, and an attachment that could never deliver now fails predictably instead of being silently ignored. In-app recipient lists are likewise bounded at delivery time: explicitly configured recipients receive a notification only inside the channel's scope (tenant members, or staff for a platform-wide channel), and recipients outside the scope are skipped (issue #567).
- The canonical dependency-lockfile security gates now block unsuppressed **MEDIUM** findings in addition to high and critical, and the gate's own default policy matches; low and unknown findings stay visible in the retained results without blocking, and the release-image gates keep their stricter block-on-every-finding (`--fail-on any`) policy (issue #568).
- The frontend build toolchain's `undici` override moved to `6.28.1`, clearing the `CVE-2026-85024` denial-of-service advisory retained as Code Scanning alert #140; dependency findings now bind to the tracked lockfile paths in Code Scanning instead of a synthetic scanner-side directory (issue #568).
- Code Scanning merge protection now requires CodeQL results for pull requests targeting `main`: a new security alert at medium or higher — or a new error-level alert — blocks the merge until it is fixed or dismissed through the reviewed false-positive process, so a successful analysis run no longer implies a clean security state (issue #568).
- The canonical dependency locks moved to the advisory set's first patched releases: `pyjwt` `2.13.0` → `2.14.0` in the Python lockfile (clearing all ten CVEs, the release-image set included) and `brace-expansion` `5.0.9` → `5.0.12` / `fast-uri` `3.1.7` → `3.1.8` in the frontend lockfile, clearing the 14 dependency-gate and 10 release-image findings that a 2026-09-30 Trivy advisory-database update introduced and that blocked the gates repo-wide — `main` included — without gate-policy or suppression changes (issue #579).
- The canonical Python lockfile moved to the advisory set's first patched releases: `pyjwt` `2.14.0` → `2.15.0` and `urllib3` `2.7.0` → `2.8.0`, clearing the four findings (2 HIGH / 2 MEDIUM) that a later 2026-09-30 Trivy advisory-database update introduced in the dependency gate and the release-image rehearsal — on `main` and every open branch — without gate-policy or suppression changes.
- The canonical Python lockfile moved to the advisory set's first patched releases: `Django` `5.2.16` → `5.2.17` and `virtualenv` `21.7.0` → `21.7.12` (requiring `python-discovery` `1.5.0` → `1.6.1`), clearing the four findings (2 HIGH / 2 MEDIUM) that a subsequent 2026-10-01 Trivy advisory-database update introduced in the dependency gate — on `main` and every open branch — without gate-policy or suppression changes; the `Django` findings also apply to the release image, while `virtualenv` is development-only.
- Global catalogue authorization is now provider-scoped (issue #611). Specification and definition operations require the permission inside a concrete, active provider tenant; a role grant held in a customer tenant, a tenant group, or the All-accessible aggregate scope no longer reaches those global surfaces. Superusers keep their platform-level access, and nothing else about the operations changes.
- Attachment uploads run the declared validators (10 MB limit, extension blocklist, image signature check) before any file is stored, and the inline image proxy serves only verified raster types inline; anything else, including SVGs stored before this release, is forced to a download as `application/octet-stream` (issue #712). Authorised attachment downloads and image responses carry `Cache-Control: private, no-store` (issue #730).
- Catalogue pages no longer leak data across tenants: the embedded asset tables and counts on Asset Role, Asset Type and Status Label pages read only the active scope's assets and are hidden from catalogue viewers without `assets.view_asset` (issue #776), and catalogue list, detail and API counters are computed over scope-authorised, live child rows only (issue #781).
- Bulk import is tenant-safe: Asset Type imports require the catalogue permission inside a concrete provider tenant before preview and again in the worker, and run through the canonical create command (issue #777); a Subscription import ignores tenant values in the uploaded rows (issue #778); tenant-owned rows are bound to the importing tenant before validation (issue #779); and natural-key matching for updates is scoped to the active tenant, so a key that exists only in another tenant creates a new row in the importing tenant (issue #782).
- A tenant-scoped `extras.view_webhookdelivery` role grant no longer exposes other tenants' or global webhook deliveries; platform-wide delivery visibility is reserved to superusers (issue #717).
- A contract can no longer be linked to a purchase order of another tenant, in forms and REST writes alike (issue #713).
- Superuser workspace selection excludes archived tenants and tenant groups, and stale session pins to an archived workspace are cleared (issue #733).
- XLSX report exports store every string cell as literal text, so formula-looking values cannot execute in spreadsheet applications (issue #721).
- Authentication rate limiting admits requests from the atomic counter result, so concurrent requests can no longer pass uncounted (issue #715); GraphQL queries over `GET` consume the same throttle budget as `POST` (issue #729).
- The runtime image upgrades `libpcre2-8-0` to the current bookworm-security build (CVE-2026-103111), and the frontend lockfile moves `source-map-js` to `1.2.2` (CVE-2026-93749). The `braces` `3.0.3` advisory (CVE-2026-93687), which has no patched release, is covered by a governed, time-bounded suppression in the development toolchain lockfile (issue #627).

### Known limitations and upgrade requirements

- The supported upgrade origin for this release is `v1.0.0-beta.3`. Version skipping remains unsupported; run `migration_baseline_preflight` from the exact candidate checkout before any migration work.
- Back up the database before upgrading and plan a restore-first rollback: the report-schedule transition (`extras.0123`) and the Report Designer legacy retirement (`extras.0127`) refuse to reverse. `extras.0127` also refuses to run forward while live report templates still use the legacy CSV shape and lists every affected template; resolve them on `v1.0.0-beta.3` first.
- Keep `ITAMBOX_FEATURE_REPORT_DESIGNER` in the environment through the first upgraded start, so the one-time transition can read it (issue #565).
- The in-app Type Library is gone (issue #768). No operator data migration is required (the Library tables are dropped empty and the retired permissions are removed from roles), but bookmarks, scripts and integrations that use `/assets/type-libraries/`, the `type-libraries` REST endpoints or the GraphQL `AssetType.library` field must be removed. Reusable asset type models now come from the community catalogue repository and are loaded through **Import** on the Asset Types list by a member of a provider tenant who may add asset types.
- GraphQL is read-only (issue #612): API clients that used GraphQL mutations must move to the REST resources listed above. Plugins that contribute to the GraphQL schema must provide Strawberry types (issue #613).
- Starting with this release the official image is published under the organisation namespace `ghcr.io/itambox-community/itambox-webapp`, following the repository's move to `itambox-community/itambox-webapp`. The `1.0.0-beta.2` and `1.0.0-beta.3` images stay at `ghcr.io/itambox/itambox-webapp`. Update image references and verify attestations with `--repo itambox-community/itambox-webapp`.

## [1.0.0-beta.3] - 2026-09-28

### Changed

- Release images are published as a multi-platform index with `linux/amd64` and `linux/arm64` variants instead of an amd64-only image, so ARM64 hosts can pull the official tag directly; the release workflow builds both platforms from one reviewed commit, verifies both platform manifests fail-closed, and boot-checks both platform images before the draft release is prepared (issue #549).
- The frontend build toolchain migrated from Node.js 20 to Node.js 26: the `stylelint`, `frontend`, and E2E CI jobs, the runner-validation workflow, the production image's frontend build stage (`node:26-slim`), and the contributor prerequisites in `CONTRIBUTING.md` now use Node.js 26.
- Dashboard charts (asset status distribution and asset age distribution) are rendered with Apache ECharts instead of ApexCharts; categories, colors, tooltips, legends, empty states, light and dark theming, and the behavior across HTMX swaps and GridStack resizes are preserved, and crowded category labels rotate on narrow widgets the way the previous engine rotated them. The chart code is bundled locally with no runtime downloads and no CSP exception was added, and the ApexCharts dependency and its vendored script are removed entirely.

### Fixed

- Corrected the maturity statements in the documentation index and the SaaS Subscriptions model page to the declared capability grades: SaaS Subscriptions and Purchase Orders and Contracts are Stable; the report designer, scheduled reports, alert rules, webhooks, the Asset Request procurement seam, and SCIM provisioning remain Beta; the plugin system remains Experimental. No declared capability grade changed; only the published documentation was corrected.

### Security

- The published image installs the current `openssl`, `libssl3`, and `tzdata` security builds in its runtime stage instead of inheriting the stale base-image pins, clearing the medium- and low-severity findings that remained from the `v1.0.0-beta.2` image scan.
- The release gates now block on every unsuppressed image finding (`--fail-on any`) instead of only high and critical findings, so a cut can only pass from a scan-clean candidate; governed suppressions remain the only exception.
- A scheduled drift scan rebuilds and rescans the current `main` image weekly, so new advisories surface between releases instead of only at the next release gate.

### Known limitations and upgrade requirements

- The supported upgrade origin for this release is `v1.0.0-beta.2`. Version skipping remains unsupported, and the earlier prereleases (`v1.0.0-alpha.*`, `v1.0.0-beta.1`) are not supported origins — run `migration_baseline_preflight` from the exact candidate checkout before any migration work.

## [1.0.0-beta.2] - 2026-09-27

### Added

- The Asset Type Library was finalized on the specification model: asset types compose an explicit, ordered list of fieldsets and fields with per-target applicability, the type-library vocabulary is pinned to a canonical core set, and the runtime serves exactly this vocabulary with no development-era compatibility layer left (issue #479).
- Repair/replacement stories can be reconstructed as episodes: link maintenance records, reservations, and disposals to a repair episode (an asset plus an optional loaner/substitute) and read the grouped story on the asset detail Timeline tab (issue #504).
- Asset holders gain a read-only **Offboarding** tab that gathers everything a departing person still holds across assets, inventory, licenses, custody receipts, subscriptions, and memberships; it replaces the removed `offboard_user.py` helper (issue #498).
- Tagged releases now also publish the official container image to the GitHub Container Registry at `ghcr.io/itambox/itambox-webapp:1.0.0-beta.2`: the release workflow pushes the exact image it built, scanned, archived, and SBOM-validated, verifies the registry digest against that image, and attaches build provenance and the SPDX SBOM to it as OCI attestations. The downloadable archive, the standalone SBOM, and the registry image all describe the same reviewed commit.

### Changed

- Merged `subscriptions.Provider` into the shared `assets.Supplier` catalogue, now scoped by tenant or tenant group with null representing global scope; moved portal, account, and active fields onto suppliers, and made subscriptions reference suppliers directly with an optional procurement contract link. The cutover is a deterministic, upgrade-only migration with no compatibility aliases. This is a breaking prerelease change (issue #508).
- Added supplier links for SaaS subscriptions and asset warranties, documented when to use Contracts versus Subscriptions, and distinguished agreement entitlement quantities from linked-license seat counts in subscription details and reports (issue #500).
- Added the read-only `migration_baseline_preflight` release gate and checked manifest. The gate recognizes the current normalized baseline and the two supported predecessor states (`supported-predecessor-pre-squash`, `supported-predecessor-transition-release`) as exit-0 outcomes; partial, old, or mixed states are rejected before a cleanup attempt, and restore-first handling for interrupted non-atomic migrations is documented.
- Normalized the migration history for the #479 release: the two #479 development waves and the replaced issue-#88 originals are gone, fresh installs and both supported predecessors (pre-squash and transition release) migrate to the same final schema, and the checked baseline manifest moves to the normalized layout (issue #479). The supported-upgrade qualification driver is checked in at `scripts/qualification/migrations/run-supported-upgrade-p1p2.sh`.
- Forwarded client-IP handling is explicit and opt-in in production: `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR` and `ITAMBOX_RATELIMIT_NUM_PROXIES` configure trusted-proxy client IPs, while directly reachable deployments stay fail-closed.
- Release preparation from `main` now requires the app-owned end-to-end qualification suite to pass on the dispatched commit before the draft release is prepared.
- Scope switching preserves list context: search, filters, and paging survive a switch, scope-bound filters are dropped with a visible notice instead of an empty list, a switch from an object page lands on the list instead of a 404, and aggregate bulk confirmations name each object's tenant. The platform-wide scope is labelled **All Tenants** (superusers: **Global View**), and users can choose a personal default workspace for a tenant, tenant group, or aggregate view (issue #499).
- Tightened the first organization/membership English copy: role-form guidance, the assign-users explanation, member-selection help, role presets, and user-group help are shorter and more direct; the role assignment page and the permissions-matrix help now render reviewed German translations (part of issue #386).
- The first German asset UI text chunk uses the established glossary terms and clearer labels for asset types, locations, custody receipts, and warranties.
- Tightened the first English asset/request text slice: selection errors, request labels, custody notifications, disposal guidance, and bulk receiving copy are shorter and more direct without changing behavior.
- The desktop footer keeps its timestamp and version stamp without the optional Tabler theme credit; the full application footer is hidden below the mobile action-bar breakpoint.

### Fixed

- The demo seed dataset now tells stories the product can actually produce: a received purchase-order line materialises an asset for every unit it reports, a repair episode is preceded by the check-in that removed the device from its holder (and the device is handed back afterwards with the status it had before the re-checkout), out-of-service maintenance documents a repair window the asset's own change log recorded, and an approved asset request always carries a tenant and an allocated unit that is actually claimable. Repaired units are no longer left stranded in a repair episode whose window never closed, and seeded assignments can no longer run backwards, start before their asset was bought, or return from the future. The self-check reads a repair window from the repair label itself rather than the `pending` meta-type that In Transit and Quarantined share, closes the window at the transition that leaves repair instead of at the asset's last change of any kind, and treats an assignment that overlaps the window at any point as a contradiction rather than only one open when it began; a unit already allocated to an open request is left unreserved so that a reservation for a different holder cannot dead-end the claim. A seed self-check fails closed when any of these regresses (issue #506).
- The demo seed writes no placeholder signature payloads for accepted custody receipts, and the full-seed qualification covers the custody-receipt story end to end (issue #407).
- Disposal history is preserved through explicit cancellation: a cancelled disposal keeps its record with reason, actor, and timestamp, the asset returns to Pending, a later disposal becomes a new historical record, and effective report totals exclude cancelled rows while the history stays visible (issue #496).
- The dashboard target picker offers every canonically authorized live tenant (including managed-only MSP reach), renders each target independently of the ambient tenant, and fails closed for inaccessible, deleted, or revoked targets instead of falling back to ambient data (issue #447).
- The asset creation form now accepts a blank asset tag and generates one from the tag sequence on save, matching the model contract and the PO receiving, bulk receive, import, and clone paths (issue #503).
- Scan baskets now report an EAN that maps to several assets distinctly instead of claiming no asset matches, directing the operator to scan the asset tag (issue #502).
- Subscription annual cost now annualizes multi-year terms over their length and one-time purchases are labeled as a one-time cost instead of occupying the annual slot; zero-cost subscriptions display `0.00` instead of an omitted row or "Not set" (issue #501).
- Component Allocation create and asset quick-add are now explicitly target-only, reject silently ignored source locations, return observable HTMX success/errors, count source-backed Component checkouts only once in availability, and keep component/source/destination immutable on update (issue #393).
- Tenant-scoped pages purge pre-existing HTMX session history snapshots and no longer save new ones, preventing stale asset actions from targeting objects outside the current server-side scope or retaining tenant DOM after a workspace switch (issue #419).
- Asset list pagination now limits assignee resolution and tenant-scoped related-manager work to the rendered page instead of evaluating every asset in the active scope (issue #416).
- Asset edits no longer clear purchase and in-service dates when localized HTML5 date controls are submitted after changing the tenant, location, or another field (issue #391).
- Managed-tenant onboarding now gives the creating provider administrator explicit administrator reach and switches directly into the new tenant without adding a customer membership.
- Tenant creation now exposes only object-authorized live provider tenants to eligible non-superusers, requires an explicit provider when one is available, and uses the same onboarding projection for normal and managed-tenant routes (issue #405).
- Asset reservation quick-add now preserves a native POST fallback from asset detail pages instead of submitting a GET request (issue #390).
- List page refreshes no longer emit an HTMX `htmx:oobErrorNoTarget` console error when the applied-filter count badge is updated: the filter-toggle badge now carries the `filters-applied-count` target id that the list refresh out-of-band swap expects, so applying, clearing, loading, or saving list filters update the visible count cleanly (issue #421).
- Bulk check-in, check-out, and disposal keep their pre-seeded baskets when a target tenant is selected in an aggregate scope; every submitted asset is validated as a live asset of the bound tenant before any job is created, and job lists and cancellation follow the accessible-tenant scope in aggregate scopes (issue #424).
- Non-staff users with tenant-scoped asset request permissions can now see and use their authorized actions consistently in tenant, tenant group, and All-accessible scopes: fulfilment actors record the handover from the request detail page, the bulk-receipt toolbar follows the per-request decision, and malformed or repeated selections report a message instead of an access-denied page (issue #497).
- Asset request fulfilment consumes exactly one request unit per physical handover and distinguishes explicit completion from the recorded handover, so concurrent handovers cannot claim more than the request holds (issues #492, #493).
- Assigning an asset to a person preserves the asset's recorded base location (issue #494).
- Hardware-kit checkout follows the individual asset obligations: explicit device selection per kit row, all-or-nothing allocation that never silently substitutes a conflicting device, and owner-derived availability for tenant-owned kits (issues #495, #523, #524).
- Managed core/library definitions — custom fields and custom fieldsets — render their labels as names and hide mutation actions they do not support; bulk edit is unavailable on definition lists while changelog access and permitted local actions remain (issues #516, #518).
- Bulk asset-label jobs isolate their notifications per job and keep the job's scope, label PDFs stay downloadable from their notifications, and PDF generation failures report their actual phase instead of a single generic error (issue #453).
- Event dispatch now preserves the identity of deleted objects after the transaction commits, so event rules and webhooks receive coherent records for deletions.
- Unset optional table values render as an en dash instead of a placeholder label.

### Security

- OIDC sign-in now resolves users through a persisted, exact `(issuer, subject)` identity binding: plausible legacy email/username candidates fail closed, there is no automatic backfill, and existing OIDC users require an explicit `bind_oidc_identity` operator step (issue #454).
- Production startup now enforces the operator-documented configuration contract: a development secret-key fallback is rejected with Django `security.W009` parity, and a malformed `ITAMBOX_API_TOKEN_PEPPERS` value aborts startup instead of silently disabling token peppers.
- Job attachment downloads resolve through the canonical active-scope job visibility policy before the object-bound permission check (issue #459).
- Upgraded `djangorestframework` to 3.17.2, `pypdf` to 6.17.0, and `fast-uri` to 3.1.7 to address open dependency advisories.
- Upgraded `sqlparse` to 0.6.0 to address CVE-2026-54284, CVE-2026-59893, CVE-2026-59894, and CVE-2026-71491.
- Secret-scan suppressions are now keyed to a commit-independent file/rule/line identity, so squash, rebase, or cherry-pick integrations no longer invalidate reviewed suppressions; the previously ungoverned historical placeholder findings in the pre-rename tree are governed as well (issue #510).
- Release artifacts now include a generated SPDX SBOM and a build-provenance attestation that binds the archived release image to the repository, the reviewed commit, and the release workflow.

### Known limitations and upgrade requirements

- Supported upgrade origins for this release are the two predecessor revisions recorded in the checked migration manifest (pre-squash and transition release). Version skipping remains unsupported, and databases created by transitional development states are not recognized — run `migration_baseline_preflight` from the exact candidate checkout before any migration work.
- The supplier consolidation (issue #508) is an upgrade-only cutover with no compatibility aliases; rolling it back in place is not supported — restore the verified predecessor backup instead.
- OIDC identity bindings are not backfilled: existing OIDC users require an explicit `bind_oidc_identity --confirm` before the new login path works, and rolling back the binding code temporarily reopens mutable-claim resolution — treat the predecessor code as a security-relevant, transitional rollback target and follow the upgrade guide.
- Capabilities graded Beta or Experimental keep their documented caveats: their interfaces may still change before the stable release. Maturity grades never waive tenant isolation or security requirements.

## [1.0.0-beta.1] - 2026-08-16

### Added

- Scheduled reports with a cross-tenant scope now have an operator approval workflow: the schedule list shows the scope approval state, and a dedicated Scope Approval page approves or revokes the durable authorization (`reports.view_cross_tenant_reports`). Revocation keeps the approval history and fails delivery closed until a fresh approval covers the full scope.
- Resource grants can expire: expiry dates drive a system revocation sweep, and a scoped audit API exposes the grant-expiry history (issue #195).
- Webhook delivery is durable and observable: deliveries run through a state machine with retry handling and typed per-attempt outcomes instead of fire-and-forget sends (PR #349).
- The production GraphQL surface enables schema introspection for authenticated users and exposes an authenticated GraphiQL interface (PRs #372, #376).

### Changed

- The report-designer opt-in flag is now `ITAMBOX_FEATURE_REPORT_DESIGNER`; `ITAMBOX_REPORT_DESIGNER_ENABLED` remains a deprecated 1.x fallback. When the flag is off, scheduled delivery is skipped for non-grandfathered templates, while the migration-managed bounded grandfathered set continues to render and deliver; grandfathered templates are read-only until the designer is enabled.
- Event Rule conditions were withdrawn for 1.0: unsupported conditions fail closed and existing rows are preserved (issue #187).
- Alert-channel delivery now records typed, observable outcomes per delivery attempt (issue #185).
- Tenant-surface SCIM group reads require the `users.view_usergroup` permission (issue #193).
- Accessibility was qualified across full-page and HTMX interaction journeys, and the remaining review gaps were closed (issue #101).
- The runtime image refreshes its CA-certificate bundle during the build (issue #370).

### Fixed

- API token lifecycle: the key is shown once at creation, responses carry ETags, deletion works without a queryset, owner transfer returns 200, and creation without an active tenant fails closed (issues #341, #353).
- User configuration and asset-tag-sequence endpoints reject unknown request fields instead of silently ignoring them (issue #344, PR #354).
- `OPTIONS` on collection endpoints no longer raises 500 (issue #340).
- API root and API namespace root discovery return 200 for authenticated users instead of 500 (issues #345, #363).
- Scanner lookup resolves across all accessible tenants and accepts EAN/GTIN codes in every scan flow (issue #367).
- Frontend: page headers stack actions on mobile, the mobile header/footer order and sidebar search are corrected, the dashboard switcher aligns with the action row, and mobile dashboard changelog cards carry field headings (PRs #365, #366, #368, #373, issue #374).

### Security

- Dashboard creation through the API sets the owner from the request context and rejects owner spoofing (PR #352).
- The runtime image pins a patched nanoid dependency instead of the vulnerable override.

## [1.0.0-alpha.3] - 2026-08-12

### Added

- Added a shared typed external-integration error contract with retryable/terminal classification, safe user messages, bounded Graph retry handling, structured tenant/actor/request context, and documented follow-up boundaries for other adapters.
- Added the versioned webhook envelope v1 with additive `schema_version`, `event_id`, `delivery_id`, `attempt`, and owning-`tenant` fields across generic, Slack, and Teams payloads; strict additional-property validators must update their schemas.
- Published the 1.x compatibility, deprecation, and support policy together with a bounded external-contract inventory covering REST/GraphQL/SCIM surfaces, the webhook envelope, persisted choice values, contract-bearing settings, permission codenames, UI URL namespaces, and each capability's contract class and exclusions. A stdlib gate derives every enumerated surface from source and fails when the published contract and the code disagree.
- Added explicit Purchase Order lifecycle endpoints at `/api/procurement/purchase-orders/{id}/approve/`, `/order/`, `/receive/`, `/cancel/`, and `/reopen/`.
- Published the bounded procurement Stable qualification matrix, including existing UI, REST, service, tenant, permission, audit, currency, and PostgreSQL concurrency guarantees plus the deliberately absent surfaces.
- Added explicit, opt-in Event retention controlled by `ITAMBOX_EVENT_RETENTION_DAYS`, with observable pruning of expired events.
- Added opaque SCIM resource IDs and per-domain scoped `externalId` values; the previous identifier scheme remains readable through a 1.x dual-read window.

### Changed

- Intune discovery now records typed integration failures with safe user-facing messages and structured tenant-scoped job-log context; optional detected-software degradation is explicit in the completed result as `software_degraded`.
- Qualified the four-state Subscription lifecycle as Stable across model, UI, REST, GraphQL, import/export, assignment, seat-accounting, and daily-task boundaries, including idempotent retries and model-level tenant validation.
- Subscription status is now a closed four-state lifecycle (`active`, `suspended`, `cancelled`, `expired`) driven by explicit UI, REST, GraphQL, admin, and background actions. The canonical renewal-term field is `vendor_contract_auto_renews`; `auto_renewal` remains a 1.x read/write API compatibility alias.
- Purchase Order `status` and Purchase Order Line `qty_received` are read-only in the REST schema. API clients must use the corresponding lifecycle endpoint: differing direct writes now return HTTP 400 with sanctioned-action guidance, while identical values remain accepted and ignored for full-representation PUT compatibility. Existing rows require no migration.
- Asset Request auto-approval and the Beta Asset Request procurement seam are now opt-in through `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS`; fresh deployments leave requests pending. The legacy setting name remains a deprecated 1.x fallback with a startup warning.
- Alert rules with no configured channels now deliver nowhere instead of implicitly fanning out to every enabled tenant or tenant-less channel; platform-global in-app delivery remains explicit.
- Closed the Event action vocabulary: `EventRule.events` is validated against the supported action set ahead of the 1.0 contract freeze.
- Scheduled reports are gated on the report designer opt-in: with the designer disabled, the navigation entry is hidden, all scheduled-report routes return 404, and the background task fails closed while preserving saved rows.
- Completed the zero-error OpenAPI generation contract and the generated-client compatibility check.
- Updated locked runtime dependencies to redis-py 8.1 and django-redis 7.0.

### Fixed

- Made invalid generic list filters fail closed to an empty result while retaining field-level validation errors across full-page, HTMX, direct-query, and saved-filter requests.
- Serialized concurrent Purchase Order approvals so only one draft-to-approved transition succeeds, and preserved the Purchase Order currency on assets materialized by receiving.
- Scheduled-report runs now preserve their failure status and the original exception, keeping failed deliveries observable.
- Corrected the alert-channel delivery documentation to match shipped behavior (synchronous, single-attempt delivery).
- Made SCIM capability metadata truthful: removed the fake HTTP Basic capability, fixed `User.lastModified` handling, and wired request-id propagation.
- Custom (non-CRUD) permissions declared via `Meta.permissions` are now exposed in the role editor, making actions such as preparing and exporting custody receipts grantable through the UI.
- A valid signing session now overrides the seven-day custody bearer-link TTL, restoring assisted handoff on receipts older than seven days.
- Fixed custody handoff UI issues: QR codes have a proper quiet zone, the handoff panel is mobile-safe, actions wrap on small screens, Bootstrap collapses rebind after HTMX swaps, copy feedback is sticky with a clipboard fallback, and custody export links are no longer htmx-boosted.
- Fixed frontend issues: app-external links (docs, API, GraphQL, admin) are no longer htmx-boosted, the report preview button no longer leaks across pages, theme-token changelog panels and mobile stacking render correctly, Purchase Order and Resource Grant labels are localized, the responsive asset shell cleanup is complete, and scanner camera detections are throttled through one shared gate.

### Security

- Hardened the Intune Graph boundary against cross-registration token-cache reuse, bearer forwarding through redirects or untrusted `@odata.nextLink` hosts, provider-controlled device-ID path pivots, stale token lifetimes, and credential/payload leakage in exception and job logs.
- Added cross-tenant read/write matrices for contracts, Purchase Orders, and Purchase Order lines together with real two-connection receipt and approval race tests.
- Centralized Asset Request-to-Purchase Order linking in a tenant-locked, permission-checked, idempotent service and made failed UI linking roll back the new purchase order.
- Removed the unused global pip installation and ensurepip bootstrap from the production runtime image, with build-time checks that the copied runtime environment remains pip-free, while preserving locked uv-based dependency resolution in the builder.
- Global cross-tenant report aggregation is now permission-gated; the curated built-in report contract remains unchanged.
- Froze and proved the tenant resource-grant security boundary with cross-tenant read/write matrices and adversarial coverage.
- Removed the remaining unsafe-inline style dependency from the Content Security Policy and restored runtime dashboard styles under the hardened policy.
- Remediated the dependency security-gate findings in the locked dependency set.

## [1.0.0-alpha.2] - 2026-07-28

### Added

- Added deterministic CI ratchets for test coverage and certification, changed-code coverage, local imports, exception handling, OpenAPI diagnostics, architecture layers, and import cycles. Existing debt is explicit and cannot grow silently.
- Added an architecture decision record and contributor guidance for module layers, approved import directions, inline-import annotations, exception boundaries, and the supported public plugin API.
- Added focused security and authorization regression coverage for generic views, membership and role-grant services, login and tenant SSO entry points, inventory stock actions, and asset-form scoping.

### Changed

- Standardized Python formatting and import ordering with Ruff, reduced selected function complexity, and paid down selected findings while preserving the existing deterministic flake8 no-growth ratchet.
- Stabilized generic detail, list, create, edit, delete, and service-action views around fail-closed authorization checks, and standardized HTMX success responses for restore and service actions.
- Extracted membership and role-grant operations from presentation forms into explicit organization services with tenant-, container-, and delegated-scope enforcement.
- Consolidated accessory, consumable, and component stock actions on shared transactional services and authorization checks.
- Decomposed `AssetForm` initialization into focused collaborators while preserving tenant scoping, initial-value precedence, and validation behavior.
- Made OpenAPI generation deterministic and checked in the canonical schema plus a warning/error identity baseline.
- Made the daily subscription expiry/reminder task enumerate all tenants and use the local date, avoiding tenant omissions and one-day boundary drift.
- Updated locked dashboard and Django integration dependencies to GridStack 13.1.2, django-filter 26.1, django-htmx 1.28.0, and django-otp 1.7.0; refreshed frontend build and browser-test tooling and added browser coverage for GridStack initialization, resizing, and persisted layouts.

### Fixed

- Hardened login and tenant SSO entry points against stale tenant selection, unsafe fallback behavior, ambiguous provider routing, and signing-algorithm drift; corrected the documented tenant OIDC routes.
- Replaced security-sensitive silent exception handling with explicit, justified boundary behavior and a blocking policy gate.
- Removed an accidental internal gap report from release source archives.
- Updated PostCSS and brace-expansion dependencies past their reported security advisories.

### Security

- Added fail-closed authorization tests around shared action views, membership and RBAC mutations, tenant selection, SAML POST handling, and OIDC provider validation.
- Escaped configurable `AssetForm` tag-prefix help text so crafted values cannot break HTML attributes or inject active SVG markup.
- Made `domain-model -> presentation` imports unconditionally forbidden and made new module-top or deferred import cycles fail CI.
- Required every retained broad/silent exception, local import, cycle, and cross-layer dependency in the scanned production scope to carry a reviewable identity or inline justification.

### Known limitations and upgrade requirements

- The architecture, exception, local-import, OpenAPI, lint, and coverage baselines intentionally freeze pre-existing debt; they prevent growth but do not claim that the recorded debt is already removed.
- Upgrades from deployments that used arbitrary passphrases in `ITAMBOX_FIELD_ENCRYPTION_KEYS` must carry forward the exact previously derived Fernet key. Substituting a replacement key makes existing encrypted secrets unreadable; follow the installation guide before deploying this alpha.
- `ITAMBOX_TENANT_LDAP_CONFIGS`, `ITAMBOX_TENANT_SAML_CONFIGS`, `ITAMBOX_TENANT_OIDC_CONFIGS`, and `ITAMBOX_TENANT_INTUNE_CONFIGS` must contain JSON objects. Malformed JSON or non-object values now stop startup with `ImproperlyConfigured` instead of silently disabling the integration configuration.
- Review tenant-specific SAML and OIDC mappings before upgrading. SAML requests now require a live, configured tenant; a `default` SAML configuration is accepted only when exactly one live tenant makes it unambiguous, and missing, deleted, or inactive tenant bindings return 404.
- SaaS subscriptions, procurement, reporting, webhooks and event rules, SCIM, and the plugin lifecycle remain Beta. Their interfaces may change during the prerelease series.
- Alpha upgrades may include breaking migrations. No general version-skipping policy exists yet; review and test the exact target revision with a complete backup and rollback plan.
- The full pytest suite is not safe to run with `pytest-xdist`; use the default serial configuration.
- SQLite is not supported. PostgreSQL 15 or newer is required for development, tests, and production.

## [1.0.0-alpha.1] - 2026-07-24

### Added

- Multi-tenant asset lifecycle management for catalogues, assignments, check-in and check-out, reservations, warranties, maintenance, depreciation, disposal, and total cost history.
- Location-aware stock management for accessories, consumables, components, and kits, including barcode and QR workflows and transactional bulk operations.
- Software catalogues, installed-software records, license-seat management, suppliers, and cost centers.
- Beta subscription and procurement workflows for SaaS subscriptions, purchase orders and lines, contracts, and Asset Request fulfillment links.
- Custody receipts, digital sign-off, audit campaigns, reconciliation reports, frozen audit evidence, and CSV export.
- Tenant roles, tenant groups, delegated resource grants, scoped administration, and provenance-aware sharing for managed-service-provider environments.
- Search, tags, custom fields, saved filters, journals, attachments, labels, dashboards, reports, alerts, notification channels, event rules, and webhooks.
- REST APIs with OpenAPI, Swagger UI, and ReDoc; a scoped GraphQL schema with depth and field-count limits.
- LDAP, SAML, and OIDC sign-in; TOTP for privileged local accounts; Microsoft Intune discovery sync; and Beta SCIM 2.0 provisioning. Tenant endpoints expose Groups read-only; provider-scoped endpoints provision provider-owned Groups.
- Import and export tooling, including a Snipe-IT migration command, model-aware CSV import, and reusable export templates.
- django-q2 background jobs with tenant and user attribution, job monitoring, pending-job cancellation, retries, and retention controls. Running jobs cannot be forcibly stopped.
- A Beta plugin framework with UI, API, navigation, alert, and GraphQL extension points.
- German localization and progressive-web-app metadata for installable browser experiences.
- A production-oriented Docker Compose stack with PostgreSQL, Valkey, an application worker, health checks, a mandatory production secret-key check, and an isolated smoke test.
- MkDocs operator, integration, model, plugin, and developer documentation, including generated data-model diagrams and a release checklist.

### Changed

- Replaced legacy role assignments with the canonical `RoleGrant` and `RoleGrantScope` authorization model, including explicit cross-tenant scopes. This is a breaking prerelease data-model change.
- Standardized generic object detail, edit, and delete routes on numeric primary keys; integration routes may continue to use slugs where their contracts require them.
- Moved shared API infrastructure to `itambox.api` and standardized tenant-aware REST behavior.
- Standardized HTMX navigation, partial rendering, modal actions, toast events, and table refresh behavior.
- Made PostgreSQL mandatory in every environment and moved production cache, rate-limit, and SAML replay state to a shared Valkey or Redis backend. django-q2 continues to use PostgreSQL's ORM broker.
- Standardized direct Python dependencies in `pyproject.toml` with an exact cross-platform `uv.lock`; CI, contributors, documentation, and Docker now consume the same locked resolution. ITAMbox remains intentionally non-packageable.
- Added explicit Stable and Beta maturity labels so prerelease compatibility expectations are visible per module.

### Removed

- Removed the legacy tenant-invitation flow in favor of explicit membership and provisioning workflows.
- Consolidated the former MSP `Provider` model and dashboard into the tenant tree and scoped RBAC model.
- Removed the former `core.api` compatibility shim after moving shared API infrastructure to `itambox.api`.
- Removed legacy configuration-context behavior that no longer matched the tenant and custom-field model.

### Fixed

- Enforced data-integrity rules for active assignments, license seats, reservation overlap, soft-delete uniqueness, proceeds, and tenant-group cycles.
- Corrected tenant scope restoration, accessible-scope caching, bulk permission checks, and delegated-resource revocation edge cases.
- Made LDAP and file validation fail safely when native dependencies are unavailable on Windows.
- Restored production Docker startup checks, worker validation, PWA installability, Playwright preflight behavior, and mobile header layout.
- Updated list filtering for django-tables2 3 query-string behavior and removed legacy slug-routing fallbacks from generic UI views.
- Corrected production cache configuration and added warnings for unsafe per-process cache use in multi-worker deployments.
- Added concurrency and database constraints for workflows that previously allowed conflicting assignments, reservations, or allocations.

### Security

- Added object-level tenant enforcement and adversarial coverage for UI, REST, GraphQL, import, bulk-action, attachment, and download boundaries.
- Hardened tenant and delegated-resource authorization, role editing, privilege changes, background-task context, and API-token permission evaluation.
- Stored API tokens as peppered hashes and supported pepper rotation without retaining plaintext tokens.
- Encrypted SMTP passwords, license keys, and webhook secrets with the rotatable `ITAMBOX_FIELD_ENCRYPTION_KEYS` Fernet keyring; development installs without a configured keyring fall back to a `SECRET_KEY`-derived key.
- Blocked webhook SSRF, including redirects, private and link-local targets, and DNS-rebinding attempts.
- Added TOTP enforcement for privileged local accounts, login rate limits, SAML replay protection, secure upload and archive validation, and a nonce-based script Content Security Policy.
- Hardened CSV output, redirect validation, and template rendering against formula injection, open redirects, and cross-site scripting.
- Added deterministic, attributed change records and configurable retention or legal holds for operational audit data.

### Known limitations

- SaaS subscriptions, procurement, reporting, webhooks and event rules, SCIM, and the plugin lifecycle remain Beta. Their interfaces may change during the prerelease series.
- This alpha establishes the first compatibility baseline. Until the draft release is reviewed and published, evaluate and deploy only from a pinned source revision.
- Alpha upgrades may include breaking migrations. No general version-skipping policy exists yet; review and test the exact target revision with a complete backup and rollback plan.
- The full pytest suite is not safe to run with `pytest-xdist`; use the default serial configuration.
- SQLite is not supported. PostgreSQL 15 or newer is required for development, tests, and production.

[Unreleased]: https://github.com/itambox-community/itambox-webapp/compare/v1.4.0...HEAD
[1.4.0]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.4.0
[1.3.0]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.3.0
[1.2.1]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.2.1
[1.2.0]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.2.0
[1.1.3]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.1.3
[1.1.2]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.1.2
[1.1.1]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.1.1
[1.1.0]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.1.0
[1.0.6]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.6
[1.0.5]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.5
[1.0.4]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.4
[1.0.3]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.3
[1.0.2]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.2
[1.0.1]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.1
[1.0.0]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0
[1.0.0-rc.2]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-rc.2
[1.0.0-rc.1]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-rc.1
[1.0.0-beta.6]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-beta.6
[1.0.0-beta.5]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-beta.5
[1.0.0-beta.4]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-beta.4
[1.0.0-beta.3]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-beta.3
[1.0.0-beta.2]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-beta.2
[1.0.0-beta.1]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-beta.1
[1.0.0-alpha.3]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-alpha.3
[1.0.0-alpha.2]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-alpha.2
[1.0.0-alpha.1]: https://github.com/itambox-community/itambox-webapp/releases/tag/v1.0.0-alpha.1

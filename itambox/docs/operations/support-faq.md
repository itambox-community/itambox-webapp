# Support FAQ

This page routes common support questions to the documentation that answers
them. It summarizes and links; the [support policy](../policies/support.md),
[compatibility policy](../policies/compatibility.md),
[upgrade policy](../policies/upgrade.md), and
[security policy](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md)
remain authoritative. Maintenance is best-effort: no response, resolution, or
availability time is promised.

!!! warning "Report security vulnerabilities privately"
    Do not open a public issue for a suspected vulnerability. Use GitHub Private
    Vulnerability Reporting or email
    [security@itambox.dev](mailto:security@itambox.dev) with the subject prefix
    `[ITAMbox Security]`, as described in
    [SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md).
    Never post or attach secrets, tokens, credentials, customer or tenant data,
    database dumps, backups, `.env` files, encryption keys, or other sensitive
    values in a public issue.

## Versions, security, and reporting

### Which versions are supported, and where do I report a problem?

The current stable minor line receives regular fixes as patch releases. A
previous minor line may receive a time-boxed window for critical fixes only when
one is explicitly announced; the [support policy](../policies/support.md)
currently announces no such window. Such a window covers non-security critical
defects; security support follows
[SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md)
separately and targets only the latest published release. `main` is the
development state, not a release, and is not supported for production use.
Security support is governed by
[SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md):
the latest published release is the supported target, and older releases and
prereleases are superseded. See the [support policy](../policies/support.md) for
the full rules and the [compatibility policy](../policies/compatibility.md) for
what the 1.x promise covers.

Report security vulnerabilities only through the private channels in
[SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md),
reproducible bugs through the bug report issue form, feature requests through
the feature request issue form, and usage questions in
[GitHub Discussions](https://github.com/itambox-community/itambox-webapp/discussions).

### How do I report a security vulnerability?

Use the private channels in
[SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md)
and do not open a public issue. [Security
reporting](../security/deployment-security.md#security-reporting) lists the
details a useful report includes.

### Is my request a bug, a feature request, or community-only?

A feature request is not a commitment. Operating and tuning your deployment
(including reverse proxy, TLS, worker, cache, and database topology), identity
provider setup beyond the documented configuration keys, backup tooling, custom
integrations, data cleanup, modified builds, and releases other than the
current stable line (except non-security critical defects covered by an
explicitly announced previous-line critical-fix window) are community-only.
See [What is community-only](../policies/support.md#what-is-community-only) and
[What response to expect](../policies/support.md#what-response-to-expect).

## Login and access

### Why does login return HTTP 429, or why does the SSO button do nothing?

An HTTP 429 for all users usually means every client shares one rate-limit
bucket because the reverse proxy does not forward the real client address.
Confirm the throttle keys, then configure trusted-proxy client IP forwarding as
described in
[Troubleshooting](../operations/troubleshooting.md#429-too-many-requests-on-accountslogin-for-everyone)
and
[SSO & MFA](../usage/sso-and-mfa.md#sso-button-does-nothing-login-returns-429).
A per-process `locmem` cache also resets counters on restart; see the supported
topologies in
[Deployment Security](../security/deployment-security.md#reverse-proxies-that-do-not-forward-the-client-address).

A non-responsive SSO button has separate causes. A non-empty
`ITAMBOX_TENANT_LOGIN_DOMAINS` hides every classic SSO button, including those of
unmapped tenants, deployment-wide OIDC, and a `default` SAML entry; see
[Login-page discovery from email domains](../usage/sso-and-mfa.md#login-page-discovery-from-email-domains).
Provider-specific failures, such as an Authentik OIDC provider with an empty
`grant_types` list, are described under
[SSO & MFA](../usage/sso-and-mfa.md#sso-button-does-nothing-authentik-oidc).

### Why is a connector read-only and marked "Managed by environment"?

Environment variables are authoritative for per-tenant connectors, and
precedence is whole-entry: when `ITAMBOX_TENANT_OIDC_CONFIGS`,
`ITAMBOX_TENANT_SAML_CONFIGS`, `ITAMBOX_TENANT_LDAP_CONFIGS`,
`ITAMBOX_TENANT_INTUNE_CONFIGS`, or `ITAMBOX_TENANT_LOGIN_DOMAINS` contains an
entry for a tenant, that entry wins at runtime and the matching Admin Config UI
connector is read-only. There is no field-level merging, and mutations are
rejected with HTTP `409 Conflict`. Remove the tenant's environment entry and
restart the application to edit the connector in the UI again. Secrets are
masked; **Test Connection** remains available as a read-only diagnostic
(the LDAP connector is restricted to platform superusers entirely — edit,
delete, and test). See
[Admin Config UI](../usage/sso-and-mfa.md#admin-config-ui).

### Where do I configure SSO, login discovery, or Intune without `.env`?

Use **Authentication & Integrations** in the Admin menu: **Tenant Integrations
& SSO** lists the tenant connectors. Each tenant's detail page also
has an **Integrations & SSO** tab. The LDAP and login-discovery connectors are
edited, deleted, and tested by platform superusers only; tenant administrators
keep read access to them. UI-managed secrets are stored encrypted with
`ITAMBOX_FIELD_ENCRYPTION_KEYS`, are write-only in forms, and participate in
`rotate_encryption_keys`. **Test Connection** validates the current form
payload in memory without saving it; `last_tested_*` fields are updated only
when an unchanged saved configuration is tested. `.env` configuration remains
fully supported and is not deprecated. See
[Admin Config UI](../usage/sso-and-mfa.md#admin-config-ui) and
[Discovery sync (Intune)](../integration/discovery-sync.md#12-environment-variable-or-admin-config-ui).

### Why didn't my UI-managed Intune sync run?

The in-app django-q2 schedule requires an enabled Intune connector with
`schedule_enabled` set and a valid 5-field `schedule_cron`. A run is skipped
while a `PENDING` or `RUNNING` Intune `Job` exists for the tenant, and fails
closed when the tenant is not live, the connector is disabled, or the
configured actor is no longer authorized. The django-q2 worker must be running.
Inspect the resulting `Job` and the django-q2 `Schedule` rows in
`Operational health` / [Troubleshooting](../operations/troubleshooting.md#2-background-workers-and-scheduled-jobs),
and see [Discovery sync (Intune)](../integration/discovery-sync.md#13-running-a-sync).

### Why can't I see or assign records across tenants?

Tenant isolation and authorization are enforced, and no feature or setting
waives them. General cross-tenant access is granted through roles and
`RoleGrant`/`RoleGrantScope` rows, which assign a role to a membership or user
group with additive scope (`own`, a specific tenant, a tenant group, or all
managed); see [RBAC basics](../usage/api-tokens-and-scim.md#rbac-basics).
Resource Grants are separate: they share one inventory stock pool (component,
accessory, or consumable stock) with another tenant and grant resource access
only, never additional user permissions; see
[Resource Grants](../usage/resource-grants.md). Superuser permission checks
bypass ordinary role grants. In the Resource Grant audit path, an unbound
platform superuser receives global scope while other superuser bindings are
limited to their container; that special case is not a general guarantee for
superuser access in other code paths. Policy wording and actual superuser
scopes remain subject to maintainer reconciliation.

## Automation, reports, and notifications

### Why didn't my scheduled report, alert, or webhook run?

Scheduled reports, alerts, and webhook deliveries run in the django-q2 worker
(`qcluster`); nothing runs while the worker is down. Requirements and catch-up
behavior differ:

- **Scheduled reports** need an active schedule row. Registered django-q2
  schedules use catch-up: after downtime, each scheduling pass replays the oldest
  missed occurrence once until the backlog is worked off. Catch-up applies only
  to registered schedules; other tasks are not replayed from a missed occurrence.
  Inspect the failed-task list for errors.
- **Alerts** are evaluated daily for every active rule, and each evaluation creates
  or updates `AlertLog` entries from the full current state. Channel notification
  additionally requires the rule to be unmuted and to have at least one attached,
  enabled channel in the rule's scope. The registered daily django-q2 schedule
  uses catch-up: after downtime, missed task occurrences are replayed (oldest
  missed occurrence, one per scheduling pass). Each execution still evaluates the
  current state, not the state at the missed time, so historical alerts are not
  backfilled.
- **Webhooks** create a delivery when a pending event is processed against an
  enabled event rule with a usable target: either an attached endpoint or, for a
  legacy rule, an `action_config.url`. Endpoint state and tenant scope are
  checked when the pending event is processed, not only when the event is
  recorded. Once a delivery exists, it executes from its stored target snapshot
  (URL, method, headers, secret, `target_enabled`, `target_payload_profile`, and
  `target_payload_format`), so later endpoint or rule changes affect new events
  only.

Check the worker and queued failures in
[Background workers and scheduled jobs](../operations/troubleshooting.md#2-background-workers-and-scheduled-jobs),
then the delivery-specific guidance in
[Reports, webhooks, and notifications](../operations/troubleshooting.md#5-reports-webhooks-and-notifications),
[Scheduled Reports](../usage/reports-and-exports.md#scheduled-reports),
[Alerts & Notifications](../usage/alerts-and-notifications.md), and
[Webhooks & Automation](../usage/webhooks-and-automation.md#delivery-tracking-retries-and-redelivery).

### How do I redeliver a webhook, or retry an alert notification?

**Webhook delivery history** offers **Redeliver** for `failed`, `dead`, and
`success` deliveries; its POST action rejects every `pending` delivery and any
delivery with a future retry scheduled. The service and REST API allow a
`pending` delivery only when its claim lease has actually expired; a `pending`
row with a missing `claim_token` or `claim_expires_at` is treated as an active
claim, fail-closed. The redelivery guard checks claims only on `pending` rows:
leftover claim fields on a `failed`, `dead`, or `success` delivery do not block
redelivery, and redelivery enqueues a new delivery record. Redelivery is
refused while a retry is scheduled for the future. The source event must still
be retained, or the delivery must be a test send. Redelivery copies the
delivery's snapshotted profile and format and replays any stored event snapshot
instead of re-reading the live object. See
[Delivery snapshots, test sends, and redelivery](../usage/webhook-payloads-and-chat.md#delivery-snapshots-test-sends-and-redelivery).

Alert channel delivery is single-attempt: a completed failed attempt is final
and is not retried automatically. Recovery of a dispatch left `pending` by a
crashed run is part of a later evaluation and requires the rule to be active,
unmuted, and still matching the current condition. An unclaimed pending marker
(no claim or notification timestamp) is recoverable immediately, while a
claimed dispatch is recoverable only once its 15-minute lease has expired.
Recovery starts a fresh dispatch independently of the re-notification interval.
**Run now** queues that same evaluation against the current state for a worker
and is not an unconditional retry of a completed failed attempt. See
[Alerts & Notifications](../usage/alerts-and-notifications.md#delivery-semantics-single-attempt-policy).

### Why did my event rule stop firing after an upgrade?

Authored legacy free-form `EventRule.conditions` without `"version": 1` are
withdrawn and fail closed: they are preserved and readable, but the rule does
not dispatch. Historical empty forms such as `{"rules": []}` remain
unconditional and are not reported as withdrawn. Run
`python manage.py eventrule_withdrawn_report` to identify affected rules, then
rewrite each expression as a version 1 conditions document or clear it. See
[Event Rule Conditions](../usage/event-rule-conditions.md) and
[Migrating a legacy rule](../usage/event-rule-conditions.md#migrating-a-legacy-rule).

### How do I add object snapshots or Slack/Teams cards to webhooks?

For standard JSON deliveries, set the Webhook Endpoint's `payload_profile` to
`summary` or `detailed` to add curated object fields to `data`; the default
`metadata` profile stays compatible with the 1.x envelope. Set `payload_format`
to `slack` or `teams` for chat adapters, or use `auto` for recognized Slack and
Microsoft Teams Workflows hosts. Chat cards use the curated event snapshot
independently of the standard-envelope profile. Configure `ITAMBOX_BASE_URL`
before a new event to enable deep-link buttons and actions. See
[Webhook Payloads & Chat Adapters](../usage/webhook-payloads-and-chat.md).

### Why don't I receive email notifications or password resets?

Two separate email configurations are used, and production startup does not
require a working SMTP connection; email is sent only when a flow triggers it:

- Password-reset and other Django mail use the global `ITAMBOX_EMAIL_*`
  settings described in the [Installation guide](../operations/installation.md).
- Alert-channel email takes its primary SMTP host, port, credentials, STARTTLS
  setting, and sender from the database-backed **SMTP Outbound Email** settings
  (`EmailSettings`); the global `ITAMBOX_EMAIL_TIMEOUT` and
  `ITAMBOX_EMAIL_USE_SSL` defaults still apply to that SMTP backend.
  Scheduled reports have two email paths: direct **Recipients** email requires
  those outbound settings to be enabled and uses their sender address, while
  its transport uses the global Django email connection; email channels
  attached to a scheduled report use the notification-channel path
  (`send_notification_to_channel`) and therefore the same `EmailSettings`
  primary SMTP backend as alert-channel email.

Check both paths and the outbound timeout behavior in
[Reports, webhooks, and notifications](../operations/troubleshooting.md#5-reports-webhooks-and-notifications).
Alert evaluation is daily, and channel delivery failures are logged rather than
automatically retried; see
[Alerts & Notifications](../usage/alerts-and-notifications.md#delivery-semantics-single-attempt-policy).
Technician onboarding uses the current organization onboarding route; tenant
invitation emails were removed and are not available.

### Why does bulk import ignore stock or quantity fields?

Stock is not imported on catalogue records. Current on-hand `qty` is managed
through inventory stock records; component imports reject `qty`, `quantity`,
`location`, and `stock`. Supported catalogue fields such as `min_qty` (accessory,
consumable, and component imports) and `seats` (license imports) are imported
normally. Check the model-specific columns and restrictions in the
[Bulk CSV & YAML Import Guide](../integration/bulk_import_guide.md).

### Why do SCIM or API token requests fail?

SCIM supports a defined operation subset, and some actions are intentionally not
supported; see
[SCIM provisioning](../integration/scim.md#not-supported-by-design) and the
current limitations in
[API Tokens & SCIM](../usage/api-tokens-and-scim.md#current-limitations).
Read-only API tokens cannot perform writes. The only exception is `POST` to
`/graphql/` with query documents: the GraphQL schema exposes queries only and has
no mutation root, so no write capability exists there either. See the `1.2.1`
entry in
[CHANGELOG.md](https://github.com/itambox-community/itambox-webapp/blob/main/CHANGELOG.md).

## Upgrades, backups, and plugin recovery

### Can I skip intermediate 1.x versions when upgrading, and what if I am still on `v1.0.0-beta.5`?

Yes for intact `1.x` releases starting at **`v1.0.0`**: ITAMbox supports direct
multi-version upgrades from `v1.0.0` (or any later published `1.x` release) to
the latest `1.y.z` release without stepping through intermediate patch or minor
versions, unless the target declares a machine-enforced `required_checkpoint`.
Before upgrading, review the
[Cumulative upgrade notes](../operations/upgrades.md#cumulative-upgrade-notes)
and `CHANGELOG.md` for every version you cross, take a verified backup set, and
never combine an application upgrade with a PostgreSQL major-version change.

If you are still on **`v1.0.0-beta.5`**, direct upgrades to `1.4.0` and later
are retired: upgrade first to `v1.0.0` (or `v1.3.1`), verify the deployment,
and then upgrade directly to `1.4.0+`. See the
[upgrade policy](../policies/upgrade.md) and
[Updating a deployment](../operations/upgrades.md).

### How does automatic migration on container startup work, and how do I opt out?

The official `docker-compose.yml` runs a dedicated one-shot `migrate` service
(`restart: "no"`, `command: ["migrate"]`) that executes
`manage.py startup_migrate --mode=apply` once behind a PostgreSQL session
advisory lock before `app` and `worker` start. In that Compose stack, `app`
sets `ITAMBOX_AUTO_MIGRATE=False` (running only the fast read-only readiness
guard `--mode=verify`) and `worker` runs `--mode=wait` (never executing DDL).

For standalone `docker run` deployments and unmodified existing Compose stacks
without a `migrate` service, the container image defaults to
`ITAMBOX_AUTO_MIGRATE=True` for `web`/`gunicorn` starts, so the web container
runs `startup_migrate --mode=apply` behind the same advisory lock before
Gunicorn binds port `8000`. To opt out and run migrations explicitly out-of-band
— which is **required** behind PgBouncer `transaction` pooling or when using
split DDL/DML database roles — set `ITAMBOX_AUTO_MIGRATE=False`. Adjust the
wait/lock timeout with `ITAMBOX_MIGRATE_LOCK_TIMEOUT` (default `300` seconds).
See [Updating a deployment](../operations/upgrades.md) and
[Installation](../operations/installation.md).

### Why did my container refuse to start with a `startup_migrate` or preflight error?

Startup migrations fail closed before Gunicorn binds port `8000` or `qcluster`
starts. Inspect `docker compose logs migrate app worker` and run the read-only
diagnostic `python manage.py migration_baseline_preflight --mode=upgrade --format=json`
to identify the exact state:

- `unsupported-pre-1-0-state`: the database is on `v1.0.0-beta.5` or earlier;
  upgrade to `v1.0.0` (or `v1.3.1`) first.
- `checkpoint-required`: an active `required_checkpoint` requires installing
  the named intermediate release first.
- `interrupted-or-unreleased-state` or `recorder-missing-on-populated-db`: do
  **not** run `migrate --fake`; stop writers and follow the restore-first
  rollback procedure in [Updating a deployment](../operations/upgrades.md#rollback).
- `schema is not ready` / pending migrations with `ITAMBOX_AUTO_MIGRATE=False`:
  run the `migrate` service (or `python manage.py startup_migrate --mode=apply`
  against a direct DDL connection) before starting `app`/`worker`.
- Lock timeout or session-lock error: check whether another migration is still
  running, raise `ITAMBOX_MIGRATE_LOCK_TIMEOUT` if needed, and verify you are
  not routing `--mode=apply` through a PgBouncer `transaction` pooler.

See [`startup_migrate` and `migration_baseline_preflight`](../operations/management-commands.md#startup_migrate)
and [Upgrade or restore troubleshooting](../operations/troubleshooting.md#7-after-an-upgrade-or-restore).

### How do I back up and restore, and why are encrypted fields unreadable afterwards?

Back up the database dump, media, and the matching secrets together. Field
encryption and API-token hashing depend on configuration: when
`ITAMBOX_FIELD_ENCRYPTION_KEYS` is set, preserve the full keyring with every
active and retired key in its original order; when it is unset, keys are derived
from `ITAMBOX_SECRET_KEY`, so preserve `SECRET_KEY`. This covers encrypted
license keys, SMTP passwords, webhook secrets, and Admin Config UI integration
secrets. Likewise preserve every
configured `ITAMBOX_API_TOKEN_PEPPERS` entry, or `SECRET_KEY` when the pepper
fallback is in use. A restore without the matching keys or `SECRET_KEY` cannot
decrypt or verify the affected values. Follow
[Backup and restore](../operations/backup-restore.md),
[Secrets and key management](../security/deployment-security.md#secrets-and-key-management),
and
[Field-encryption key rotation](../security/deployment-security.md#field-encryption-key-rotation).

### Why does a plugin fail to start or fail the compatibility check?

Version-incompatible plugins are skipped, while a missing package or invalid
configuration can abort startup. Run `python manage.py plugins --check` in the
same image and configuration, then follow the
[Plugin Removal and Recovery Runbook](../operations/plugin-runbook.md) and the
[Plugin trust model](../security/deployment-security.md#plugin-trust-model).

### Why can't I use SQLite, Python 3.13, or an older PostgreSQL version?

SQLite is rejected at settings load. PostgreSQL 16 or 18 is supported; the
bundled stack and primary test lanes run 18, with a compatibility lane on 16.
Python 3.12 is the supported and qualified interpreter for running and developing
ITAMbox; 3.13 is not yet supported. See the
[Database reference](../operations/installation.md) and the project's
[CONTRIBUTING.md](https://github.com/itambox-community/itambox-webapp/blob/main/CONTRIBUTING.md)
for development requirements.

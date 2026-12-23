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
previous minor line receives a time-boxed window for critical fixes only when
one is explicitly announced; the [support policy](../policies/support.md)
currently announces no such window. `main` is the development state, not a
release, and is not supported for production use. Security support follows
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

Report it privately through GitHub Private Vulnerability Reporting or by email to
[security@itambox.dev](mailto:security@itambox.dev) with the subject prefix
`[ITAMbox Security]`. Do not open a public issue. The security policy lists the
details a useful report includes and how coordinated disclosure works; see also
[Security reporting](../security/deployment-security.md#security-reporting).

### Is my request a bug, a feature request, or community-only?

A feature request is not a commitment. Operating and tuning your deployment
(including reverse proxy, TLS, worker, cache, and database topology), identity
provider setup beyond the documented configuration keys, backup tooling, custom
integrations, data cleanup, and non-latest or modified builds are community-only.
See [What is community-only](../policies/support.md#what-is-community-only) and
[What response to expect](../policies/support.md#what-response-to-expect).

## Login, access, and capabilities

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
`grant_types` list, are listed under
[SSO & MFA](../usage/sso-and-mfa.md#sso-button-does-nothing-login-returns-429).

### Why can't I see or assign records across tenants?

Tenant isolation and authorization are enforced, and no capability grade waives
them. General cross-tenant access is granted through roles and
`RoleGrant`/`RoleGrantScope` rows, which assign a role to a membership or user
group with additive scope (`own`, a specific tenant, a tenant group, or all
managed); see [RBAC basics](../usage/api-tokens-and-scim.md#rbac-basics).
Resource Grants are separate: they share one inventory stock pool (component,
accessory, or consumable stock) with another tenant and grant resource access
only, never additional user permissions; see
[Resource Grants](../usage/resource-grants.md). An unbound platform superuser
operates in system scope without a tenant, while a tenant- or group-bound
superuser remains limited to that tenant or group container.

### Why is a capability inactive, or why is its maturity badge missing?

Capability state is declared per capability, not per module. Run
`python manage.py capabilities --format json` for the authoritative capability
key, grade, activation mode, current state, and deciding source; a probe that
cannot run is reported as `error` with only the exception type. The compact
maturity badge is supplementary evidence, not the source of truth: it is
intentionally absent for Stable capabilities and for surfaces the capability
registry does not own, so a missing badge does not mean the capability is
inactive. See [Capability Maturity](../operations/capability-maturity.md) and
[Capability troubleshooting](../operations/troubleshooting.md#3-a-capability-is-off-or-a-betaexperimental-badge-is-missing).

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
- **Alerts** need an active rule with attached, enabled channels in the rule's
  scope. Evaluation runs daily and is state-based; a missed evaluation is not
  replayed, and the next successful run evaluates the full current state.
- **Webhooks** need an enabled event rule and endpoint when a new event is
  recorded. Once a delivery exists, it executes from its stored target snapshot
  (URL, method, headers, secret, and `target_enabled`), so later endpoint or
  rule changes affect new events only.

Check the worker and queued failures in
[Background workers and scheduled jobs](../operations/troubleshooting.md#2-background-workers-and-scheduled-jobs),
then the delivery-specific guidance in
[Reports, webhooks, and notifications](../operations/troubleshooting.md#5-reports-webhooks-and-notifications),
[Scheduled Reports](../usage/reports-and-exports.md#scheduled-reports),
[Alerts & Notifications](../usage/alerts-and-notifications.md), and
[Webhooks & Automation](../usage/webhooks-and-automation.md#delivery-tracking-retries-and-redelivery).

### How do I redeliver a webhook, or retry an alert notification?

Webhook delivery history offers **Redeliver** for `failed`, `dead`, and
`success` deliveries. Redelivery creates a new delivery and is allowed while no
pending claim is live and no future retry is scheduled; a `pending` delivery
whose claim lease has expired is eligible, while a live claim or scheduled retry
is refused. The source event must still be retained, or the delivery must be a
test send. See
[Webhooks & Automation](../usage/webhooks-and-automation.md#delivery-tracking-retries-and-redelivery).

Alert channel delivery is single-attempt: a completed failed attempt is final
and is not retried automatically. A dispatch left `pending` by a crashed run is
recovered by a later evaluation once its 15-minute claim lease expires; a fresh
dispatch is started only by a rule's re-notification interval or **Run now**.
See
[Alerts & Notifications](../usage/alerts-and-notifications.md#delivery-semantics-single-attempt-policy).

### Why don't I receive email notifications or password resets?

Two separate email configurations are used, and production startup does not
require a working SMTP connection; email is sent only when a flow triggers it:

- Password-reset and other Django mail use the global `ITAMBOX_EMAIL_*`
  settings described in the [Installation guide](../operations/installation.md).
- Alert-channel email uses the database-backed **SMTP Outbound Email** settings
  (`EmailSettings`). Scheduled-report email requires those settings to be
  enabled and uses their sender address, while its transport uses the global
  Django email connection.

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

### How do I upgrade to 1.3.0, and which configuration changes are required?

`v1.3.0` declares `v1.2.1` as its supported upgrade origin and introduces no new
database migrations. Review the operational defaults in
[Updating a deployment](../operations/upgrades.md): for the bundled Compose
stack set `ITAMBOX_VALKEY_PASSWORD` (it fails closed without it), and set
`ITAMBOX_TRUST_PROXY_HEADERS=True` only when every request reaches the app
through a trusted proxy that sets or overwrites `X-Forwarded-Proto` (`https`
when TLS terminates at the proxy). Run
`python manage.py migration_baseline_preflight --format=json` against the
intended database before proceeding; see the
[upgrade policy](../policies/upgrade.md) and
[Upgrade or restore troubleshooting](../operations/troubleshooting.md#7-after-an-upgrade-or-restore).

### How do I back up and restore, and why are encrypted fields unreadable afterwards?

Back up the database dump, media, and the matching secrets together. Field
encryption and API-token hashing depend on configuration: when
`ITAMBOX_FIELD_ENCRYPTION_KEYS` is set, preserve the full keyring with every
active and retired key in its original order; when it is unset, keys are derived
from `ITAMBOX_SECRET_KEY`, so preserve `SECRET_KEY`. Likewise preserve every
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
[Plugin Removal and Recovery Runbook](../operations/plugin-runbook.md). Plugins
are trusted Django apps that run inside the application process and are not
sandboxed; see
[Plugin trust model](../security/deployment-security.md#plugin-trust-model).

### Why can't I use SQLite, Python 3.13, or an older PostgreSQL version?

SQLite is rejected at settings load. PostgreSQL 16 or 18 is supported; the
bundled stack and primary test lanes run 18, with a compatibility lane on 16.
Python 3.12 is the supported and qualified interpreter for running and developing
ITAMbox; 3.13 is not yet supported. See the
[Database reference](../operations/installation.md) and the project's
[CONTRIBUTING.md](https://github.com/itambox-community/itambox-webapp/blob/main/CONTRIBUTING.md)
for development requirements.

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

The current stable minor line receives fixes; `main` is the development state,
not a release, and is not supported for production use. Report security
vulnerabilities only through the
private channels in
[SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md),
bugs with the [bug report template](https://github.com/itambox-community/itambox-webapp/issues/new/choose),
feature requests with the feature request template, and usage questions in
[GitHub Discussions](https://github.com/itambox-community/itambox-webapp/discussions).
See the [support policy](../policies/support.md) for the full rules and the
[compatibility policy](../policies/compatibility.md) for what the 1.x promise
covers.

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

Usually every client shares one rate-limit bucket because the reverse proxy does
not forward the real client address. Confirm the throttle keys, then configure
trusted-proxy client IP forwarding as described in
[Troubleshooting](../operations/troubleshooting.md#429-too-many-requests-on-accountslogin-for-everyone)
and
[SSO & MFA](../usage/sso-and-mfa.md#sso-button-does-nothing-login-returns-429).
A per-process `locmem` cache also resets counters on restart; see the supported
topologies in
[Deployment Security](../security/deployment-security.md#reverse-proxies-that-do-not-forward-the-client-address).

### Why can't I see or assign records across tenants?

Tenant isolation and authorization are enforced, and no capability grade waives
them. Access within and across tenants is granted through roles and explicit
tenant resource grants; see
[Guarantees no grade waives](../policies/compatibility.md#guarantees-no-grade-waives),
[RBAC basics](../usage/api-tokens-and-scim.md#rbac-basics), and
[Resource Grants](../usage/resource-grants.md).

### Why is a capability inactive, or why is its maturity badge missing?

Capability state is declared per capability, not per module. Run
`python manage.py capabilities` to see each capability's declared grade,
activation mode, current state, and deciding source; a probe that cannot run is
reported as `error` with only the exception type. See
[Capability Maturity](../operations/capability-maturity.md) and
[Capability troubleshooting](../operations/troubleshooting.md#3-a-capability-is-off-or-a-betaexperimental-badge-is-missing).

## Automation, reports, and notifications

### Why didn't my scheduled report, alert, or webhook run?

Scheduled work runs in the django-q2 worker (`qcluster`), and a stopped worker
silently skips runs. Delivery also requires the relevant records to exist and be
enabled: an active schedule row, an enabled event rule and webhook endpoint, or an
active alert rule with attached, enabled channels. Check the worker and queued
failures in
[Background workers and scheduled jobs](../operations/troubleshooting.md#2-background-workers-and-scheduled-jobs),
then the delivery-specific guidance in
[Reports, webhooks, and notifications](../operations/troubleshooting.md#5-reports-webhooks-and-notifications).

To redeliver a failed webhook, open the endpoint's delivery history and redeliver
a completed delivery while its source event is retained and no pending or future
retry is live. See
[Scheduled Reports](../usage/reports-and-exports.md#scheduled-reports),
[Alerts & Notifications](../usage/alerts-and-notifications.md), and
[Webhooks & Automation](../usage/webhooks-and-automation.md#delivery-tracking-retries-and-redelivery).

### Why don't I receive email notifications, password resets, or invitations?

Production requires working SMTP settings; see the email variables in the
[Installation guide](../operations/installation.md) and the outbound timeout
behavior in
[Reports, webhooks, and notifications](../operations/troubleshooting.md#5-reports-webhooks-and-notifications).
Alert-rule evaluation is daily, and channel delivery failures are logged rather
than retried: see
[Alerts & Notifications](../usage/alerts-and-notifications.md#delivery-semantics-single-attempt-policy).

### Why does bulk import ignore stock or quantity fields?

Stock and quantity are managed through inventory stock records, not by importing
a bare quantity on a catalogue item. Check the model-specific columns and
restrictions in the
[Bulk CSV & YAML Import Guide](../integration/bulk_import_guide.md).

### Why do SCIM or API token requests fail?

SCIM supports a defined operation subset, and some actions are intentionally not
supported; see
[SCIM provisioning](../integration/scim.md#not-supported-by-design) and the
current limitations in
[API Tokens & SCIM](../usage/api-tokens-and-scim.md#current-limitations).
Read-only API tokens cannot perform write operations, with the read-only GraphQL
endpoint as the documented exception; see the `1.2.1` entry in
[CHANGELOG.md](https://github.com/itambox-community/itambox-webapp/blob/main/CHANGELOG.md).

## Upgrades, backups, and plugin recovery

### How do I upgrade to 1.3.0, and which configuration changes are required?

`v1.3.0` declares `v1.2.1` as its supported upgrade origin and introduces no new
database migrations. Review the operational defaults in
[Updating a deployment](../operations/upgrades.md): set `ITAMBOX_VALKEY_PASSWORD`
for the bundled Compose stack (it fails closed without it) and set
`ITAMBOX_TRUST_PROXY_HEADERS=True` when TLS terminates at a trusted reverse
proxy. Run `python manage.py migration_baseline_preflight --format=json` against
the intended database before proceeding; see the
[upgrade policy](../policies/upgrade.md) and
[Upgrade or restore troubleshooting](../operations/troubleshooting.md#7-after-an-upgrade-or-restore).

### How do I back up and restore, and why are encrypted fields unreadable afterwards?

Back up the database dump, media, and the matching secrets and field-encryption
keyring together; a restore without the original keyring cannot decrypt
encrypted fields. Preserve every active and retired key in its original order and
keep `ITAMBOX_API_TOKEN_PEPPERS` with the set. Follow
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

SQLite is rejected at settings load, and only PostgreSQL 16 or 18 is supported;
the bundled stack and primary test lanes run 18, with a compatibility lane on 16.
Python 3.12 is the supported and qualified interpreter for running and developing
ITAMbox; 3.13 is not yet supported. See the
[Database reference](../operations/installation.md) and the project's
[CONTRIBUTING.md](https://github.com/itambox-community/itambox-webapp/blob/main/CONTRIBUTING.md)
for development requirements.

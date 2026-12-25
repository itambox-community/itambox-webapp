# Troubleshooting

Ordered by the most common failure classes. Deeper procedures live in
[Backup & Restore](backup-restore.md), [Upgrades](upgrades.md), the
[Recovery qualification drill](recovery-drill.md), and the
[Management Commands](management-commands.md) reference.

## 1. Is the application healthy?

```bash
curl -I https://itam.example.com/health/
```

A reachable health endpoint answers `200`. If the host or port is wrong, check
`ITAMBOX_ALLOWED_HOSTS` (unrecognized hosts receive HTTP 400) and the reverse
proxy configuration (see [Installation](installation.md), section *Terminate
TLS at a reverse proxy*).

If the application does not start at all, the container logs are the first
evidence:

```bash
docker compose logs --tail=200 app worker
```

Startup-blocking conditions are loud: production refuses the insecure
`ITAMBOX_SECRET_KEY` fallback, SQLite is rejected at settings load, and
malformed `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS` JSON aborts startup.
Fix those in `.env`, then restart.

## 2. Background workers and scheduled jobs

Scheduled work (retention pruning, alert-rule evaluation, subscription
expiries, resource-grant expiry, scheduled-report delivery) is executed by the
django-q2 worker (`qcluster`). **A stopped worker silently skips runs** — no
error is raised anywhere.

1. Check that the worker process is running: `docker compose ps` (service
   `worker`).
2. Verify the registered schedules:
   ```bash
   python manage.py shell -c "
   from django_q.models import Schedule
   for s in Schedule.objects.all():
       print(f'{s.name}: {s.func} (next: {s.next_run})')
   "
   ```
3. Inspect recent failures:
   ```bash
   python manage.py list_failed_tasks --limit 20
   ```
   The `Failure` table is pruned by `prune_changelog` per
   `ITAMBOX_QTASK_FAILED_RETENTION_DAYS` (see [Data Retention](data-retention.md)).

For a one-shot summary of worker, scheduler, queue and failure state run
`python manage.py operational_health` (see [Operational health](operational-health.md)).

If a worker was down, distinguish registered scheduler occurrences from other
work. The configured django-q2 scheduler has `catch_up=True`: it replays missed
occurrences for registered schedules until it catches up. Check the schedule's `next_run`/status and allow that replay to
proceed before considering manual execution; an ad hoc invocation can duplicate
the effect. Catch-up does not replay arbitrary queued tasks or work that was
never registered as a schedule. For an unscheduled operation, first verify its
own idempotency and current state, then use its documented recovery procedure.

## 3. A capability is "off" or a Beta/Experimental badge is missing

Capability state is declared per capability, not per module:

```bash
python manage.py capabilities
```

- **Inactive, opt-in capability** — check the activation source: the
  configuration setting (`ITAMBOX_PLUGINS`,
  `ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS`) or the application object
  (active Scheduled Report row, enabled `EventRule`, active `AlertRule`). The Report Designer is always on and needs no setting. See
  [Capability Maturity](capability-maturity.md).
- **`error` state** — the capability's probe could not run (for example the
  database is unreachable); the exception *type* is shown, never the message.
- **Plugin version mismatch or startup failure** — a version-incompatible
  plugin is skipped; a missing package, invalid configuration, or other
  startup failure aborts the process. Run `python manage.py plugins --check`
  in the same image and configuration before restart; see the
  [plugin runbook](plugin-runbook.md).

## 4. Data inconsistencies or suspected cross-tenant issues

```bash
python manage.py integrity_report
```

reports tenant-integrity violations (null tenants, stock/tenant conflicts,
cross-tenant assignments, RBAC inconsistencies) read-only. Use `--json` for
scripting and `--fail-on-findings` to gate a pipeline. Individual rows can be
proposed for repair as `TenantResourceGrant` payloads via `--proposals`.

## 5. Reports, webhooks, and notifications

- **Scheduled report did not arrive** — confirm the schedule row is active,
  the `qcluster` worker is running, and SMTP works (see below). Scheduled
  Reports require at least one active schedule row; the Report Designer needs
  no setting. A stopped worker is the most common cause.
- **Webhook not delivered** — deliveries are durable and recorded: open the
  endpoint's delivery history under **Extras → Webhooks → <endpoint>** for the
  attempt count, status, and latest outcome. Once the endpoint is fixed, a
  completed delivery can be manually redelivered while its source event is
  retained and no pending or future retry is live (requires
  `extras.change_webhookendpoint`). Also check the `EventRule.enabled` flag,
  legacy withdrawn conditions (run `python manage.py eventrule_withdrawn_report`
  and see [Event Rule Conditions](../usage/event-rule-conditions.md)), the
  `WebhookEndpoint` URL/secret, and the worker. Target settings including
  `payload_profile` and `payload_format` are snapshotted per delivery, so edit
  the endpoint and trigger a new event rather than expecting an existing
  delivery to change; see
  [Webhook Payloads & Chat Adapters](../usage/webhook-payloads-and-chat.md).
- **No alert emails** — alert-rule evaluation is daily, not continuous, and
  channel delivery failures are logged, not retried. Alert-channel email takes
  its primary SMTP host, port, credentials, STARTTLS setting, and sender from
  the database-backed **SMTP Outbound Email** settings (`EmailSettings`), not
  from the global `ITAMBOX_EMAIL_*` connection values. The SMTP backend still
  uses the global timeout and implicit-SSL defaults, so `ITAMBOX_EMAIL_TIMEOUT`
  and `ITAMBOX_EMAIL_USE_SSL` remain relevant to this path. Check that the rule
  is unmuted and has an attached, enabled email channel in its own scope, verify
  those settings, and inspect the logs for the channel delivery attempt.
  Password-reset and other Django mail use the full `ITAMBOX_EMAIL_*`
  configuration (see **Email generally broken**).
- **Email generally broken** — outbound SMTP is bounded by
  `ITAMBOX_EMAIL_TIMEOUT` (default 10 s). Verify host/port/TLS settings, then
  send a test reset/invite email. Raise `ITAMBOX_LOG_LEVEL` to `DEBUG` to
  inspect mail logging during the test, then reset it.

## 6. Rate limiting or client-IP confusion

### `429 Too many requests` on `/accounts/login/` for everyone

**Symptom:** the login page (or a login submit) returns the plain-text
response `Too many requests. Please try again in a minute.` with status 429,
for several users at once, after only a handful of attempts. With SSO the
button appears to do nothing: the SSO entry is on the login page, which is
itself throttled, so the redirect to the identity provider never happens.
There is no ITAMbox error page and no SSO error.

**Cause:** login throttling keys on the resolved client address. If your
reverse proxy does not forward the client address in a way ITAMbox reads, every
request resolves to the proxy's own address and all clients share one bucket
(5 requests per 60 seconds by default).

**Confirm:** inspect the throttle keys in the cache (shown for the Valkey/Redis
backend; use the database number from `ITAMBOX_REDIS_URL`, default `1`):

```bash
valkey-cli -n 1 --scan --pattern '*ratelimit_*'
```

Keys look like `:1:ratelimit_<client-ip>_/accounts/login/`. If several users
sign in from different machines but only one key appears, and its address is
your proxy (a private or container-network address), that confirms the shared
bucket. Distinct public addresses per user mean this is not your problem. With
`locmem` the counters are per process and cannot be listed from outside; switch
to the shared backend first (see below).

**Fix:** make the proxy append the real client address to `X-Forwarded-For`,
then set `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR=True` and
`ITAMBOX_RATELIMIT_NUM_PROXIES` to the number of trusted proxies. Wait for the
window (60 seconds) to expire before retesting. Supported topologies and the
consequences of giving up client-based throttling are in
[Deployment Security](../security/deployment-security.md#reverse-proxies-that-do-not-forward-the-client-address).
For SSO symptoms see [SSO & MFA](../usage/sso-and-mfa.md#sso-button-does-nothing-login-returns-429).

### Other rate-limit symptoms

- 429s for legitimate users behind a proxy — enable
  `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR=True` **only** when every request
  goes through your trusted proxy, and set `ITAMBOX_RATELIMIT_NUM_PROXIES` to
  the hop count.
- 429s that should not exist in a direct deployment — keep
  `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR=False`; a spoofed `X-Forwarded-For`
  would otherwise bypass per-IP limits.
- Limits resetting on every restart — the `locmem` cache is per-process; keep
  `RATELIMIT_CACHE=default` and configure the shared backend with
  `ITAMBOX_CACHE_BACKEND=redis` and `ITAMBOX_REDIS_URL`. See
  [Deployment Security](../security/deployment-security.md).

## 7. After an upgrade or restore

- Everything above applies; additionally verify the applied migration identity
  and the schema against evidence from before the change:
  `python manage.py capture_schema_evidence` and
  `python manage.py capture_recovery_evidence` are the drill tools for exactly
  this ([Recovery qualification drill](recovery-drill.md)).
- If a restored database contains encrypted fields that no longer decrypt, the
  keyring used to encrypt is missing — restore the matching
  `ITAMBOX_FIELD_ENCRYPTION_KEYS` set ([Backup & Restore](backup-restore.md),
  [Deployment Security](../security/deployment-security.md)).
- Rollback is a redeploy of the previous reviewed revision plus database
  restore — see [Upgrades](upgrades.md).

## 8. Still stuck?

- Raise `ITAMBOX_LOG_LEVEL` to `DEBUG`, reproduce, and collect
  `docker compose logs`; reset to `INFO`/`WARNING` afterwards.
- Cross-check the data model page for the affected object (context-sensitive
  help in the UI) and the [management commands](management-commands.md)
  reference.
- Ask in [GitHub Discussions](https://github.com/itambox-community/itambox-webapp/discussions)
  with sanitized logs — never paste secrets, tokens, or real hostnames.

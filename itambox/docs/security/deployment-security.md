# Deployment Security

This page collects the deployment-facing security controls an operator
configures, verifies, and maintains. Feature-specific guidance lives in the
linked pages; here you find the operational overview. The standalone
[SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md)
covers vulnerability reporting — **do not report vulnerabilities through
public GitHub issues**; contact [security@itambox.dev](mailto:security@itambox.dev).

## Secrets and key management

| Secret | Where it is used | If lost or compromised |
|---|---|---|
| `ITAMBOX_SECRET_KEY` | Django cryptographic signing (sessions, CSRF, password-reset tokens) | Sessions and signed values invalidate; **if `ITAMBOX_FIELD_ENCRYPTION_KEYS` is unset, all encrypted fields become permanently unreadable** (the derived key changes) |
| `ITAMBOX_FIELD_ENCRYPTION_KEYS` | Fernet keyring for license keys, SMTP passwords, webhook secrets, and Admin Config UI integration secrets (OIDC, SAML, LDAP, Intune) | Encrypted fields are permanently unreadable; **no recovery path exists** |
| `ITAMBOX_API_TOKEN_PEPPERS` | Server-side HMAC peppers for API tokens at rest | Tokens hashed under a removed/unknown pepper stop validating; a leaked pepper plus a database dump enables offline token guessing |
| `ITAMBOX_DB_PASSWORD` | PostgreSQL authentication | Full database access |

Generation and production classification are documented in the
[installation guide](../operations/installation.md). Back up the complete secret set
together with the database and media — see [Backup & Restore](../operations/backup-restore.md)
for the backup contract. The keyring, peppers, and `.env` are a **unit** with
the database dump: restoring a dump without its keys yields unreadable
encrypted fields and invalidated tokens.

## Field-encryption key rotation

Rotation is supported by the keyring design: the **first** key encrypts, **all**
listed keys decrypt. The rotation command covers `License.product_key`,
`EmailSettings.smtp_password`, `WebhookEndpoint.secret`,
`WebhookDelivery.target_secret`, `SignatureProviderConfig.secrets_encrypted`,
and `TenantIntegrationConfig.secrets_encrypted` (Admin Config UI credentials
for OIDC, SAML, LDAP, and Intune, including soft-deleted rows).

1. Take and verify a full database backup. Put the **new** key first and retain
   the old key after it: `ITAMBOX_FIELD_ENCRYPTION_KEYS=<NEW>,<OLD>`. Do not use
   `<OLD>,<NEW>`: the first key remains the encryption key.
2. Restart every application and worker process so all use the same keyring.
   Run `python manage.py rotate_encryption_keys --dry-run`, review its output,
   then run `python manage.py rotate_encryption_keys` to re-encrypt the fields
   listed above with the new primary key.
3. Verify the rotated values can be decrypted while both keys are configured.
   Once rotation and verification succeed, you can remove the old key from the
   live `ITAMBOX_FIELD_ENCRYPTION_KEYS` keyring; retain it in your offline
   secrets backup only for as long as older database backups encrypted under
   that key may still need to be restored.

Keep both keys configured through verification. Removing an old key before
verification or discarding it from offline backups can make restored historical
backups unreadable. Command details: [Management Commands](../operations/management-commands.md).

## API-token pepper rotation

`ITAMBOX_API_TOKEN_PEPPERS` is a JSON object mapping **numeric rotation IDs**
to secrets of at least 50 characters. New tokens are hashed under the
**highest** ID; validation tries every configured pepper, so older IDs keep
existing tokens valid.

To rotate:

1. Add a new, higher rotation ID with a fresh secret, keeping every existing
   entry: `{"1": "<old>", "2": "<new>"}`.
2. Restart the application. New tokens are peppered under the highest ID;
   existing tokens continue to validate.
3. Remove old IDs only when you accept that tokens hashed under them stop
   validating — there is no automatic re-hash. Re-issue affected tokens
   first, or keep the old mapping indefinitely.

Validation falls back to a `SECRET_KEY`-derived pepper only when the setting
is unset/blank — production starts with a loud warning in that state, and
tokens hashed under the fallback stop validating once a dedicated mapping is
configured (re-issue them after the cutover). An explicitly supplied
**non-blank** value that is not a valid mapping **aborts production startup**
with a secret-free diagnostic; malformed configuration never silently falls
back (see [Installation](../operations/installation.md)). The fallback is only
appropriate for development.

## Trusted proxies and forwarded client IPs

Client-IP handling is used by the rate limiter:

| Setting | Default | Meaning |
|---|---|---|
| `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR` | `False` | Read client IP from `X-Forwarded-For`. Enable **only** when every request reaches the app through a trusted proxy that overwrites/appends this header (for example a Cloudflare Tunnel or an ingress you control). Directly reachable deployments must keep it disabled, otherwise a spoofed header bypasses per-IP rate limits. |
| `ITAMBOX_RATELIMIT_NUM_PROXIES` | `1` | How many trusted hops are appended by your proxy chain. Must be a positive integer; startup fails otherwise. |
| `ITAMBOX_TRUST_PROXY_HEADERS` | `False` | Trust `X-Forwarded-Proto` from the reverse proxy by setting Django's `SECURE_PROXY_SSL_HEADER`. Enable **only** when every request passes through the trusted proxy; directly reachable deployments leave it disabled so a forged header cannot influence request security. |

SSL termination and the `X-Forwarded-Proto` header are handled by the reverse
proxy — see [Installation](../operations/installation.md), section *Terminate TLS at a
reverse proxy*.

## Rate limiting

Login (`/accounts/login/`) and password reset (`/accounts/password_reset/`)
requests are rate-limited per **resolved client address and path**: the cache
key has the form `ratelimit_<client-ip>_<path>`, and every request to those
paths counts, `GET` included. The default is 5 requests per 60 seconds per
key. The limit state lives in the cache:

- With `ITAMBOX_CACHE_BACKEND=locmem` (development default) limits are
  per-process and reset on restart — acceptable for single-worker setups only.
- Keep `RATELIMIT_CACHE=default`; `default` is the configured cache alias. In
  production set `ITAMBOX_CACHE_BACKEND=redis` and configure
  `ITAMBOX_REDIS_URL` so that alias uses shared Redis/Valkey and limits hold
  across all gunicorn workers.

### Reverse proxies that do not forward the client address

Throttling keys on the address ITAMbox resolves for the request. If your
proxy does not supply the real client address in a form ITAMbox reads, the
resolved address is the proxy's own, and **all clients share one bucket**: a
few concurrent logins, or one person retrying, produce
`429 Too many requests` on `/accounts/login/` for everyone.

How the address is resolved:

- `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR=False` (default): the socket peer
  address (`REMOTE_ADDR`) is used. Behind any proxy this is the proxy's
  address, so every client shares a bucket.
- `ITAMBOX_RATELIMIT_USE_X_FORWARDED_FOR=True`: the `N`-th entry counted from
  the right of the `X-Forwarded-For` header is used, where `N` is
  `ITAMBOX_RATELIMIT_NUM_PROXIES`. With `N=1` that is the right-most entry,
  the address your nearest proxy appended. With `N=2` it is the second from
  the right (one more trusted proxy in front of ITAMbox), and so on. If the
  header has fewer than `N` entries, ITAMbox uses its first entry; if the
  header is absent, it uses `REMOTE_ADDR`.
- Only `X-Forwarded-For` is read. `Forwarded`, `X-Real-IP` and
  `CF-Connecting-IP` are ignored.

Raising `ITAMBOX_RATELIMIT_NUM_PROXIES` does not help when the proxy never
puts the client address into `X-Forwarded-For`: the counted entry is still
the proxy's address. The value must equal the number of trusted proxies that
actually append to the header, no more.

Supported configurations:

| Topology | Setting |
|---|---|
| ITAMbox directly reachable | `USE_X_FORWARDED_FOR=False`. |
| One proxy that appends the client address to `X-Forwarded-For` | `USE_X_FORWARDED_FOR=True`, `NUM_PROXIES=1`. |
| Two trusted proxies in a row (for example a load balancer in front of an ingress), both appending | `USE_X_FORWARDED_FOR=True`, `NUM_PROXIES=2`. |
| Proxy that cannot supply the client address | Enable its forwarded-for option or replace it; see below if that is impossible. |

The proxy must overwrite or append to the header and never pass a
client-supplied value through untouched, otherwise a forged header bypasses
the limit. `ITAMBOX_RATELIMIT_NUM_PROXIES` must be a positive integer; startup
fails otherwise, so there is no "zero proxies" setting.

If the proxy genuinely cannot supply the client address, client-based
throttling cannot work behind it. ITAMbox has no environment switch to turn it
off, and the limit and period (`RATELIMIT_LIMIT`, `RATELIMIT_PERIOD`) are
Django settings that are not exposed as environment variables. The honest
options are to apply per-client rate limiting in the proxy itself, where the
address is known, and to raise `RATELIMIT_LIMIT` through a custom settings
module so the shared bucket stops tripping. Doing so gives up ITAMbox's own
brute-force and password-reset flood protection on these endpoints: the proxy
rule becomes the only defence, and local-password logins (including break-glass
accounts) are only as protected as that rule. Do not do this without a
replacement control.

!!! note "Throttling is per address, not per account"
    The limiter does not look at the submitted username or email. One address
    (or, behind a non-forwarding proxy, one shared bucket) can therefore block
    every login attempt from that address, including legitimate ones. There is
    no per-account lockout.

To confirm the symptom, see
[Troubleshooting, section 6](../operations/troubleshooting.md#6-rate-limiting-or-client-ip-confusion).

## SSO security expectations

- Local-password logins by superusers and owner-admin roles are subject to
  TOTP MFA enforcement in production (`ITAMBOX_REQUIRE_MFA`, default `True`).
- LDAP, SAML, and OIDC logins always delegate MFA to the identity provider;
  `ITAMBOX_REQUIRE_MFA` does not apply to them.
- SAML replay protection relies on the shared cache; with `locmem` it is
  per-process and weaker. Use the Redis/Valkey backend when your deployment
  authenticates via SAML.
- Per-tenant SSO configuration comes from environment JSON keyed by tenant slug
  or from the encrypted Admin Config UI. Environment entries are authoritative
  and render the matching UI connector read-only — see
  [Admin Config UI and integration secrets](#admin-config-ui-and-integration-secrets)
  and [SSO & MFA](../usage/sso-and-mfa.md#admin-config-ui).
- API tokens are bound to a tenant and can additionally be restricted to
  allowed client IPs/CIDRs (fail closed on unparseable IPs) — see
  [API Tokens & SCIM](../usage/api-tokens-and-scim.md).

## Admin Config UI and integration secrets

The in-app Admin Config UI manages per-tenant OIDC, SAML, LDAP, login
discovery, and Intune connectors, plus the install-wide requisition
auto-approval thresholds. `.env` configuration remains supported and is never
deprecated.

- **Environment-over-UI precedence is whole-entry.** An environment entry for a
  `(tenant, config type)` pair is authoritative at runtime and renders that
  connector read-only with a **Managed by environment** badge naming the
  controlling variable. There is no field-level merging; any UI-managed row for
  the same pair is ignored. Mutations against environment-managed entries are
  rejected server-side with HTTP `409 Conflict`. Secrets of environment-managed
  entries are masked and never rendered in HTML inputs, data attributes, or
  JavaScript. **Test Connection** stays available as a read-only diagnostic
  (for LDAP the entire connector, test included, is restricted to platform
  superusers — see **Authorization** below).
- **Secret storage.** Secrets are separated from non-secret settings and stored
  encrypted in `TenantIntegrationConfig.secrets_encrypted` using the
  `ITAMBOX_FIELD_ENCRYPTION_KEYS` Fernet keyring (`enc$` prefix). Secret
  mutation is tracked through `secrets_version` and `secrets_updated_at`; no
  plaintext secret is stored in the shared cache. When
  `ITAMBOX_FIELD_ENCRYPTION_KEYS` is unset or blank, the Admin Config UI shows
  a warning banner because encryption falls back to a `SECRET_KEY`-derived key;
  rotating `SECRET_KEY` then makes stored integration secrets unreadable.
- **Write-only secrets.** Secret form fields are write-only. Leaving a secret
  blank on edit preserves the stored ciphertext, entering a new value rotates
  it, and an explicit clear action removes optional secrets.
- **Dry-run testing.** **Test Connection** validates the current form payload
  (including unsaved edits) in memory without persisting it. Stored secrets are
  resolved in memory for the probe and never returned. Probes enforce strict
  timeouts, disallow redirects on token and metadata requests, require HTTPS
  in production for remote endpoints, and return sanitized diagnostics instead
  of raw exceptions, response bodies, tokens, or bind passwords. Every outbound
  HTTP(S) probe routes through the SSRF-guarded pinned transport
  (`core.http.request_pinned`): targets are validated against loopback,
  link-local (including cloud metadata endpoints), private and otherwise
  non-routable addresses — failing closed on unresolvable hosts — and the
  connection is pinned to the validated address, so a tenant-admin-controlled
  payload cannot turn a dry-run into an SSRF probe of internal services.
  Blocked targets surface as a generic configuration error without naming
  internal addresses or DNS answers. The LDAP bind probe is the one non-HTTP
  probe: it opens a raw TCP connection to the configured `SERVER_URI`, and
  python-ldap offers no pinnable transport comparable to `request_pinned`, so
  the entire LDAP connector — edit, delete, and test — is gated to platform
  superusers instead of being address-validated (blocking private ranges
  would break internal directory servers). Saved
  configurations that were explicitly tested have their `last_test_status`
  updated; draft payloads never do. See
  [Test Connection (dry-run)](../usage/sso-and-mfa.md#test-connection-dry-run).
- **SAML metadata sources.** UI-managed (database) SAML entries support inline
  IdP metadata XML only (an `inline` string or list of strings, plus the
  optional ITAMbox-only `idp_entity_id` hint): any other metadata source key —
  `local` file paths, `remote` URLs, `mdq`/`mdfile`/`loader` or unknown keys —
  would make pysaml2 read arbitrary server files, perform unpinned outbound
  fetches (SSRF) or import arbitrary classes on every SAML request, and
  non-object payloads (pysaml2 list specs) would resolve through `importlib`.
  All of these are refused in the Admin Config UI form, again by model
  validation on save (including the pre-save validation signal), and at load
  time in `core.auth.saml`, which treats a non-compliant database row as
  unconfigured; the runtime loader additionally hands pysaml2 only the
  normalized inline XML, never the raw stored object. Environment-managed
  entries (`ITAMBOX_TENANT_SAML_CONFIGS`) are operator-controlled and keep the
  full pysaml2 metadata contract.
- **Authorization.** Tenant-scoped write operations require the standard
  Django model permission `core.change_tenantintegrationconfig` anchored to
  the exact target tenant (viewing uses `core.view_tenantintegrationconfig`),
  so permissions on a sibling tenant do not authorize changes. Install-wide
  auto-approval requires a superuser. `OIDC_GROUP_PROVIDER_ROLE_MAPPING` may
  only be edited by platform superusers. Claiming login-discovery domains
  through the UI is restricted to platform superusers. The LDAP connector is
  managed by platform superusers only (edit, delete, test): the saved
  `SERVER_URI` targets every outbound LDAP connection — the sync job and
  login attempts alike — so a tenant-admin edit would be a blind port-scan
  oracle; tenant admins keep read access and can still trigger LDAP sync
  against the operator-configured directory.
- **Audit logging.** Every UI configuration mutation writes an `ObjectChange`
  entry with actor, timestamp, target tenant, changed non-secret settings, and
  `secrets_version` / `secrets_updated_at` deltas. `updated_at`,
  `secrets_encrypted`, `last_tested_at`, `last_test_status`, and
  `last_test_message` are excluded from change logging, so neither plaintext
  nor ciphertext secrets appear in audit history. Tenant-scoped rows log
  against their tenant; install-wide rows log globally (`tenant=None`).
- **Data transfer.** `TenantIntegrationConfig` and `TenantLoginDomain` are
  denied in generic CSV/YAML import and export, failing closed instead of
  exporting secret material.
- **Key rotation.** `rotate_encryption_keys` covers
  `TenantIntegrationConfig.secrets_encrypted` alongside the other encrypted
  fields listed above.

## Backup protection

A database backup contains **encrypted** values, not plaintext secrets — but
that protection is only as good as the key handling around it:

- Store field-encryption keys, token peppers, and `.env` separately from
  routine application backups, in an access-controlled secrets store.
- Restore drills must include the secret set; a restore without keys is a
  data-loss event, not a recovery.
- Keep backups long enough to cover retention-window decisions — pruning in
  the live database does not retroactively protect a backup taken before the
  prune (see [Data Retention](../operations/data-retention.md)).

## Application-defined permission codenames

Tenant role permissions store identifiers as `app_label.codename`. The
following explicit custom permissions are defined by ITAMbox; standard Django
model permissions are separate. These identifiers name the permission, not a
blanket grant: the corresponding operation still applies its tenant, object,
and workflow authorization checks.

| Codename | Meaning |
|---|---|
| `assets.add_delegated_assetrequest` | Request assets on behalf of others |
| `assets.approve_assetrequest` | Approve asset requests |
| `assets.fulfill_assetrequest` | Fulfill or claim asset requests |
| `assets.dispose_asset` | Record asset disposal or end-of-life |
| `compliance.prepare_custodyreceipt` | Prepare custody-receipt signing sessions |
| `compliance.export_custodyreceipt` | Export custody receipts |
| `core.view_recyclebin` | View the Recycle Bin |
| `core.change_recyclebin` | Restore from the Recycle Bin |
| `core.delete_recyclebin` | Purge from the Recycle Bin |
| `procurement.approve_purchaseorder` | Approve or submit a purchase order |
| `procurement.receive_purchaseorder` | Receive stock from a purchase order |

## Plugin trust model

Plugins are **trusted, unsandboxed, in-process Python/Django code**: enabling
a plugin is equivalent to installing trusted application code with access to
the process, the database, and the host network. See the
[plugin guide](../plugins/getting_started.md) and the
[plugin removal and recovery runbook](../operations/plugin-runbook.md) before enabling
anything.

## Security reporting

Follow [SECURITY.md](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md):
report privately through [security@itambox.dev](mailto:security@itambox.dev)
with the subject prefix `[ITAMbox Security]`, or via GitHub Private
Vulnerability Reporting — never through public issues. The latest published
stable release is the current supported target; reports against `main` are
still welcome, and response or remediation times are not guaranteed.
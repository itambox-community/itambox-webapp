# Discovery sync

ITAMbox can pull device inventory from Microsoft Intune. Other discovery systems
can push inventory through the [Discovery Upsert API](discovery-upsert-api.md),
the idempotent `POST /api/assets/discovery/upsert/` endpoint with dry-run
previews and structured per-item results. The lookup-then-create REST recipe
in section 2 remains available as a fallback, but it is not a server-side
upsert.

---

## 1  Microsoft Intune connector

### 1.1  Azure app registration

1. In the Azure portal, go to **Entra ID → App registrations → New registration**.
2. Give it a name (e.g. *ITAMbox Intune Sync*), choose **Accounts in this
   organizational directory only**, and click **Register**.
3. In the app's **Certificates & secrets** blade, create a **Client secret**.
   Copy the value now — it is shown only once.
4. In **API permissions → Add a permission → Microsoft Graph → Application
   permissions**, add:
   - `DeviceManagementManagedDevices.Read.All`
5. Click **Grant admin consent** for your organisation.
6. Note the **Application (client) ID** and **Directory (tenant) ID** from the
   app's Overview blade.

### 1.2  Environment variable or Admin Config UI

Set `ITAMBOX_TENANT_INTUNE_CONFIGS` to a JSON object keyed by ITAMbox **tenant
slug**:

```json
{
  "acme": {
    "azure_tenant_id": "<Directory tenant ID from Azure>",
    "client_id": "<Application client ID from Azure>",
    "client_secret": "<Client secret value>",
    "create_missing": true,
    "default_status": "deployable",
    "sync_software": true
  }
}
```

Alternatively, configure a tenant's Intune connector in
**Admin → Authentication & Integrations → Tenant Integrations & SSO** (also
reachable from the tenant's **Integrations & SSO** tab). A UI-managed
configuration stores `client_secret` encrypted at rest with
`ITAMBOX_FIELD_ENCRYPTION_KEYS` and is covered by
`python manage.py rotate_encryption_keys`. See
[Admin Config UI](../usage/sso-and-mfa.md#admin-config-ui) for secret
rotation, test-connection, permission, and audit details.

Environment precedence is whole-entry: an `ITAMBOX_TENANT_INTUNE_CONFIGS`
entry for a tenant is authoritative, overrides any UI-managed configuration for
that tenant, and renders it read-only (**Managed by environment**). There is no
field-level merging. Configuring Intune in `.env` remains fully supported and
is not deprecated.

| Key | Type | Default | Purpose |
|-----|------|---------|---------|
| `azure_tenant_id` | string | required | Azure Directory (tenant) ID |
| `client_id` | string | required | Azure Application (client) ID |
| `client_secret` | string | required | Azure client secret value |
| `create_missing` | bool | `false` | Create an Asset when no tenant-local serial-number match exists |
| `default_status` | string | `"deployable"` | StatusLabel slug assigned to newly created assets |
| `sync_software` | bool | `true` | Process detected apps into InstalledSoftware records |
| `schedule_enabled` | bool | `false` | Enable the in-app django-q2 schedule for this connector (UI-managed) |
| `schedule_cron` | string | `"0 3 * * *"` | 5-field cron expression for the in-app schedule; env-managed entries that set it are reconciled idempotently |

When configured through `ITAMBOX_TENANT_INTUNE_CONFIGS`, the client secret
stays in the environment. When configured through the Admin Config UI, only
encrypted ciphertext is stored in the database and the plaintext is never
rendered back. The keys are lowercase and case-sensitive; uppercase variants
are not aliases. The `globex` example below is a separate tenant
configuration, not a provider token that can cross tenant boundaries.

Multiple tenants are supported by adding additional top-level keys:

```json
{
  "acme":   { "azure_tenant_id": "...", "client_id": "...", "client_secret": "..." },
  "globex": { "azure_tenant_id": "...", "client_id": "...", "client_secret": "..." }
}
```

### 1.3  Running a sync

**Run synchronously (for example from an OS scheduler):**

```bash
python manage.py sync_intune --tenant acme --now
```

`--dry-run` simulates the sync without writing. The command requires a
tenant slug that exists, a matching effective Intune configuration (an
`ITAMBOX_TENANT_INTUNE_CONFIGS` entry or a UI-managed Intune configuration for
the tenant), and an existing superuser to attribute the resulting changes to.
Without `--now` it creates a Job and enqueues the sync with django-q2; `--now`
runs it inline and blocks until finished.

**Test the connection and run a dry-run sync in the Admin UI:**

The Intune connector's **Test Connection** action validates the current form
payload without saving it and probes Microsoft Graph with a token request that
bypasses the token cache. Raw tokens and response bodies are never returned.
A saved UI-managed configuration also offers **Run Dry-Run Sync**, which
enqueues `sync_tenant_intune(..., dry_run=True)` with a fresh Job and performs
no writes. See [Test Connection (dry-run)](../usage/sso-and-mfa.md#test-connection-dry-run).

**Schedule nightly in the Admin UI (django-q2):**

A UI-managed Intune configuration with `schedule_enabled` set and a valid
5-field `schedule_cron` registers a django-q2 `Schedule` row named
`intune-sync-tenant-<tenant pk>` on save (on transaction commit). Each run
calls `assets.tasks.intune_sync.run_scheduled_intune_sync(tenant_id)`, which:

1. acquires a PostgreSQL transaction advisory lock and skips the run while a
   `PENDING` or `RUNNING` Intune `Job` exists for the tenant;
2. verifies the tenant is live and its effective Intune configuration is
   enabled;
3. resolves an active actor and verifies authorization, failing closed if the
   actor is no longer authorized; and
4. creates a fresh `Job` (`intune-sync:<tenant slug>`) and invokes the sync.

Disabling the schedule or the connector, deleting the configuration, or
soft-deleting the tenant removes the `Schedule` row. An env-managed entry may
also set `schedule_cron`; its schedule is reconciled idempotently and removed
once the setting is no longer present.

**Schedule nightly with the host/container scheduler:**

The synchronous command remains available as a fallback. Use your host or
container scheduler to run it once per night, for example at 03:00:

```cron
0 3 * * * cd /path/to/itambox && python manage.py sync_intune --tenant acme --now
```

The command creates and updates its own Job. Do not schedule
`Command.handle` or call `sync_tenant_intune` directly: that task requires the
tenant, actor, and Job IDs established by the command or by
`run_scheduled_intune_sync`. Monitor the resulting Job in ITAMbox.

### 1.4  What the sync does

1. **Match** — every Intune device is matched to an `Asset` in ITAMbox by
   `serial_number` (case-insensitive), scoped to the tenant.
2. **Update** — matched assets receive discovery facts in `custom_field_data`:
   `intune_device_id`, `intune_last_sync`, `os_version`.
3. **Create** (when `create_missing: true`) — unmatched devices get a new
   `Manufacturer`, `AssetType`, and `Asset`. The asset's status is set to the
   configured `default_status`.
4. **Holder hint** — if `userPrincipalName` is present, it is recorded as
   `intune_primary_user`; on matched assets, `intune_primary_user_matched` also
   records whether a tenant-local `AssetHolder.upn` matched. This is discovery
   metadata only: it does not create an assignment or check out the asset.
5. **Software** (when `sync_software: true`) — detected apps are upserted into
   `InstalledSoftware` with `discovered_by_agent="Intune"` and a refreshed
   `last_seen_date`, keyed by asset, software, and detected version. Optional
   app discovery or persistence failures are recorded on the Job instead of
   aborting the device sync.

Results are stored in a `Job` record visible in the Jobs UI.

---

## 2  Generic "push from anything" recipe

For new integrations, prefer the
[Discovery Upsert API](discovery-upsert-api.md): it provides deterministic
matching, dry-run previews, per-item conflict reporting and optional software
sync in one request. The recipe below uses plain resource endpoints for
environments that cannot call the upsert endpoint; it is a lookup-then-create
workflow and is not atomic.

Any system with HTTP access can use the REST API, subject to the token owner's
permissions and the tenant boundary. Adapt the pattern for your discovery
source, after mapping its records to ITAMbox IDs and writable fields.

### 2.1  Obtain an API token

In ITAMbox, go to **Profile → API tokens → Add token** and copy the value.

### 2.2  Example script (~40 lines)

```python
"""
Minimal ITAMbox discovery push — adapt for SCCM, Jamf, Lansweeper, etc.
"""
import requests

ITAMBOX_URL   = "https://itambox.example.com"
API_TOKEN     = "your-token-here"
HEADERS = {
    "Authorization": f"Token {API_TOKEN}",
    "Content-Type":  "application/json",
}

def get_or_create_asset(serial: str, name: str, asset_type_id: int, status_id: int) -> dict:
    """Look up an asset by serial; create it if missing (not atomic upsert)."""
    r = requests.get(
        f"{ITAMBOX_URL}/api/assets/assets/",
        params={"serial_number": serial},
        headers=HEADERS,
        timeout=30,
    )
    r.raise_for_status()
    results = r.json()["results"]
    if results:
        return results[0]

    # Resolve these IDs beforehand from the same tenant: asset_type_id and
    # status_id are writable PK fields. `status` is read-only.
    r = requests.post(
        f"{ITAMBOX_URL}/api/assets/assets/",
        json={"name": name, "serial_number": serial,
              "asset_type_id": asset_type_id, "status_id": status_id},
        headers=HEADERS,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()

def push_installed_software(asset_id: int, software_id: int, version: str, agent: str):
    """Create an InstalledSoftware record. A duplicate is raised to the caller."""
    r = requests.post(
        f"{ITAMBOX_URL}/api/software/installed-software/",
        json={
            "asset_id":            asset_id,
            "software_id":         software_id,
            "version_detected":    version,
            "discovered_by_agent": agent,
        },
        headers=HEADERS,
        timeout=30,
    )
    r.raise_for_status()

# Example: push one device
# Resolve both IDs inside the target tenant before the call.
asset = get_or_create_asset(serial="SN99999", name="MY-LAPTOP-001",
                            asset_type_id=ASSET_TYPE_ID, status_id=STATUS_ID)
push_installed_software(
    asset_id=asset["id"],
    software_id=42,   # look up via /api/software/software/?name=...
    version="5.0.1",
    agent="MySCCMScript",
)
```

This template needs tenant-valid IDs and appropriate create/change
permissions. A POST creates a resource; it is not an upsert. The client-side
GET-then-POST sequence can race, so handle conflicts and retry/reconcile by
reading the resource again where appropriate. Key endpoints are:

| Endpoint | Purpose |
|----------|---------|
| `GET  /api/assets/assets/?serial_number=…` | Find asset by serial |
| `POST /api/assets/assets/` | Create asset |
| `PATCH /api/assets/assets/{id}/` | Update asset fields |
| `GET  /api/software/software/?name=…` | Find software catalogue entry |
| `POST /api/software/software/` | Create software catalogue entry |
| `POST /api/software/installed-software/` | Create installed software record |

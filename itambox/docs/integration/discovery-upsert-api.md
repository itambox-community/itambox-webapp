# Discovery Upsert API

`POST /api/assets/discovery/upsert/` is the push ingestion contract for external
MDM, RMM, endpoint-management and scripting tools (for example Jamf, NinjaOne,
Ansible, or PowerShell). A caller sends a batch of discovered devices in one
request; ITAMbox matches each item deterministically to an existing asset in the
caller's tenant, creates or updates the asset and its discovery link, and
returns a structured per-item report.

The endpoint is designed for scheduled, repeatable sync jobs:

- Identical re-sends are idempotent and produce no `ObjectChange` noise beyond
  the discovery link's heartbeat timestamp.
- `dry_run=true` runs the full matching, RBAC and validation pipeline without
  writing data or advancing asset-tag sequences.
- Every item reports what happened (`create`, `update`, `unchanged`, `skipped`,
  `conflict`, or `error`) instead of failing the whole batch unexpectedly.
- Discovery never checks assets in or out, never creates assignments, and never
  deletes or disposes assets. A matched `primary_user_upn` is recorded as a
  read-only hint; an administrator still performs custody actions in the UI.

Related pages: [Discovery sync](discovery-sync.md) for the built-in Microsoft
Intune connector and the non-upsert lookup-then-create recipe,
[Developer Integration Guide](developer_guide.md) for general REST
authentication and pagination, and
[Software Catalog & Maintenance](../usage/software-catalog-and-maintenance.md)
for installed-software records.

---

## 1  Endpoint at a glance

| Property | Value |
|---|---|
| Method and path | `POST /api/assets/discovery/upsert/` |
| Authentication | `Authorization: Token <api-token>` (write-enabled) or a single-tenant browser session |
| Tenant binding | Exactly one active tenant from the token or session; no tenant selector in the payload |
| Request format | JSON object (`Content-Type: application/json`) |
| Batch size | 1–200 items per request (configurable with `ITAMBOX_DISCOVERY_MAX_BATCH_SIZE`, default `200`) |
| Dry-run control | `dry_run` body field, `?dry_run=true` query parameter, or both when they agree |
| Rate limit | Dedicated `discovery_upsert` scope: `120/min` per authenticated user by default, in addition to the standard `user` throttle (`1000/hour`) |
| OpenAPI | `GET /api/schema/`, Swagger UI at `/api/schema/swagger-ui/`, ReDoc at `/api/schema/redoc/` |

The deployed OpenAPI schema is authoritative for the revision you run. The
endpoint is tenant-scoped and subject to the API throttle limits; a throttled
caller receives `HTTP 429`.

---

## 2  Authentication, tenant binding and RBAC

### 2.1  Authentication and single-tenant binding

Create a dedicated API token for the integration (**Profile → API tokens**;
see [API Tokens, SCIM Provisioning & RBAC](../usage/api-tokens-and-scim.md#using-a-token)).
The token must be:

- **Write-enabled** — read-only tokens are rejected for this `POST` endpoint.
- **Bound to the target tenant** — every token belongs to exactly one tenant.
  The endpoint never asks the caller to name a tenant and never guesses one.

Send the authenticated request with:

```http
Authorization: Token <api-token>
Content-Type: application/json
```

A browser session is accepted only when it resolves to a single active tenant.
Requests resolved to a tenant-group scope, the "All accessible tenants" scope,
or no tenant at all fail closed with `HTTP 403`; the endpoint never creates
tenant-less assets or fans a discovery push out across tenants.

All lookups are filtered to the active tenant:

- Discovery links are matched by `(tenant, source, external_id)`.
- Serial numbers and asset tags are matched inside the tenant only.
- `location` and `cost_center` slug references must exist in the active tenant.
- Cross-tenant references and cross-tenant assets are not disclosed; an unknown
  or foreign reference produces an item-level validation error.

### 2.2  Required permissions

Permissions are evaluated for the authenticated user against the active tenant
(a write-enabled token does not bypass role permissions).

| Operation | Required permission(s) |
|---|---|
| Perform any discovery upsert | `assets.add_asset` **or** `assets.change_asset` |
| Create an asset (`mode: "upsert"`) | `assets.add_asset` |
| Update a matched asset, discovery facts or `specification_patch` | `assets.change_asset` |
| Sync `installed_software` (`merge` or `replace`) | `software.add_installedsoftware` and `software.change_installedsoftware` |
| Remove unreported software rows (`software_sync_mode: "replace"`) | `software.delete_installedsoftware` |
| Create a new `Software` catalog entry | `software.add_software` |
| Create missing manufacturer / Asset Type entries (`create_missing_catalog: true`) | `assets.add_manufacturer` and `assets.add_assettype` |
| Create a missing software publisher while syncing software | `assets.add_manufacturer`; `create_missing_catalog` must be `true` |

A missing batch-level permission rejects the request before any item is
written. A missing permission for a particular operation, such as creating an
asset without `assets.add_asset`, also rejects the request with `HTTP 403`
rather than silently skipping the item.

---

## 3  Request contract

### 3.1  Envelope

```json
{
  "source": "jamf",
  "dry_run": false,
  "mode": "upsert",
  "atomic": false,
  "software_sync_mode": "merge",
  "create_missing_catalog": false,
  "default_status": "available",
  "items": [
    { "external_id": "jamf-device-4821", "serial_number": "SN-EXAMPLE-0001" }
  ]
}
```

| Field | Type | Default | Rules and purpose |
|---|---|---|---|
| `source` | string | **required** | Normalized lowercase discovery source slug matching `^[a-z0-9][a-z0-9_-]{1,63}$` (2–64 characters, starts with a lowercase letter or digit). Namespaces `external_id` values and stamps `InstalledSoftware.discovered_by_agent`. |
| `items` | array | **required** | 1–200 item objects (see [item fields](#32-item-fields)). |
| `dry_run` | boolean | `false` | Preview mode. May also be supplied as the query parameter `?dry_run=true`. |
| `mode` | string | `"upsert"` | `"upsert"` creates unmatched assets; `"update_only"` never creates and reports unmatched items as `skipped`. |
| `atomic` | boolean | `false` | `false` isolates each item in its own savepoint; `true` makes the batch all-or-nothing. |
| `software_sync_mode` | string | `"merge"` | `"merge"`, `"replace"`, or `"ignore"`; applies when an item includes `installed_software`. |
| `create_missing_catalog` | boolean | `false` | When `true`, unknown manufacturers, Asset Types and software publishers may be created; requires the catalog permissions in [section 2.2](#22-required-permissions). |
| `default_status` | string | omitted | `StatusLabel` slug used **only for newly created assets** when an item omits `status`. An unknown slug rejects the request with `HTTP 400`. |

Envelope rules:

- Unknown top-level keys, unknown keys inside an item, `specification_patch`,
  or an `installed_software` entry, wrong types, a non-object item, or an
  empty/oversized `items` list fail the request with `HTTP 400`; unknown keys
  are not silently dropped.
- If both the query parameter and the body supply `dry_run` and the values
  disagree, the request fails closed with `HTTP 400` so an accidental write
  cannot result from conflicting controls. The query parameter accepts only
  `true` or `false` (case-insensitive); any other value is rejected with
  `HTTP 400` on the `dry_run` field. The body `dry_run` must be a JSON boolean.
- A malformed `source` (for example uppercase, whitespace, or too short)
  fails with `HTTP 400`.
- Boolean fields must be JSON booleans, not strings such as `"true"` or
  numbers.
- Invalid `mode`, `software_sync_mode`, or wrong-typed `default_status` values
  fail with `HTTP 400`.

### 3.2  Item fields

Each item must provide at least one match key: `external_id` and/or
`serial_number`. Every item returns a `results[]` entry with its zero-based
`index`.

| Field | Type / limit | Behaviour |
|---|---|---|
| `external_id` | string, ≤ 255 | Source-native device identifier. Together with `source`, identifies one active `AssetDiscoveryLink`. Required unless `serial_number` is supplied. |
| `serial_number` | string, ≤ 100 | Matched case-insensitively inside the tenant. When matching by `external_id`, a blank stored serial is backfilled and a different non-blank serial is a conflict. |
| `asset_tag` | string, ≤ 50 | Asset tag for creation, or a requested tag change on update. Collisions with active or soft-deleted assets in the tenant are conflicts. |
| `name` | string, ≤ 255 | Asset name. Required when creating an asset; omitted or unchanged values leave an existing name alone. |
| `manufacturer` | string, ≤ 255 | Manufacturer name or slug. Must be paired with `model`. |
| `model` | string, ≤ 255 | Asset Type model name. Must be paired with `manufacturer`. |
| `category` | string, ≤ 100 | Category slug. With `manufacturer`/`model`, must match the resulting Asset Type's category; cannot be used alone when the asset has no Asset Type. |
| `asset_role` | string, ≤ 100 | Asset role slug. |
| `status` | string, ≤ 100 | Status label slug. A status of type `deployed` (`In Use`) cannot be set by discovery; transitions must satisfy the asset state machine and an active assignment requires deployed status. |
| `location` | string, ≤ 100 | Location slug, resolved in the active tenant only. |
| `cost_center` | string, ≤ 100 | Cost-center slug, resolved in the active tenant only. |
| `primary_user_upn` | string, ≤ 255 | Holder hint. Stored in the discovery link's facts as `primary_user_upn`, with `primary_user_matched` set by a case-insensitive lookup against tenant `AssetHolder.upn`. Never creates or changes an `AssetAssignment`. |
| `last_seen_at` | ISO-8601 datetime | Source observation timestamp. Defaults to ingestion time when omitted; naive timestamps are treated as UTC. Heartbeats update the link without creating `ObjectChange` rows. |
| `facts` | object, ≤ 100 top-level keys and ≤ 64 KiB serialized per item | Free-form discovery telemetry with finite JSON values. Merged into the link's existing facts; key names in `facts_updated` show what changed. See the payload and merged-result bounds below. |
| `specification_patch` | object | `{"set": {<field_key>: <value>}, "clear": [<field_key>, ...]}`. Applied through the canonical specification service, enforcing Asset Type fieldsets, types, required fields and choice sets. Only `set` and `clear` are accepted. |
| `installed_software` | array, ≤ 2000 entries | Software entries, each with `name` (required, ≤ 255), `publisher` (≤ 255), `version` (≤ 100, defaults to empty), `install_date` (`YYYY-MM-DD`), and `last_seen_at` (ISO-8601; defaults to the item `last_seen_at`). Duplicate `(name, version)` entries within one item are rejected. |

Payload bounds enforced while parsing:

- A `facts` payload with more than 100 top-level keys or more than 64 KiB of
  serialized JSON, or an `installed_software` array with more than 2000
  entries, rejects the entire request with `HTTP 400` (also in non-atomic
  mode). The merged facts object stored on an existing link must also stay
  within 100 top-level keys and 64 KiB; exceeding the merged bound is an
  item-level error for that item instead.
- Unknown keys inside `specification_patch` or an `installed_software` entry
  are envelope errors (`HTTP 400`). Unknown custom-field keys inside
  `specification_patch.set` are item-level validation errors.

Reference resolution:

- `status`, `asset_role` and `category` are resolved by slug from the shared
  catalog; `location` and `cost_center` are resolved by slug inside the active
  tenant.
- `manufacturer` is matched by name or slug (case-insensitive), and the Asset
  Type by `(manufacturer, model)`. Unknown entries produce an item error unless
  `create_missing_catalog` is `true`, in which case missing catalog rows are
  created once for the batch (with tenant-safe unique slugs).
- Items that include `manufacturer` without `model`, or `model` without
  `manufacturer`, are item errors.
- `specification_patch` is validated against the effective Asset Type
  specification. Unknown field keys, wrong value types, missing required
  fields, and category/Asset-Type mismatches are item errors and write nothing.
  Switching an asset to a different Asset Type validates the patch against the
  destination definition.

---

## 4  Matching and conflict matrix

Matching is deterministic and tenant-local.

### 4.1  Pre-flight duplicate check

Before any database lookup, the batch is checked for duplicates:

- the same `external_id` appearing in more than one item,
- the same `serial_number` (case-insensitive) appearing in more than one item,
- the same `asset_tag` appearing in more than one item.

All participating items are reported as `conflict` with code
`DUPLICATE_IN_BATCH`; there is no last-write-wins behaviour.

### 4.2  Resolution matrix

For each item, ITAMbox looks up:

- `asset_by_ext`: the active discovery link for `(tenant, source, external_id)`
  and its asset;
- `asset_by_serial`: the active asset in the tenant whose serial number matches
  case-insensitively.

| `asset_by_ext` | `asset_by_serial` | Outcome |
|---|---|---|
| Same asset | Same asset | Match by `external_id`; update or `unchanged`. |
| Asset A | None | If A has a blank serial, match by `external_id` and backfill the serial. If A has a non-blank different serial, conflict `SERIAL_MISMATCH`. |
| None | Asset B | If B has no active link for `source`, match by `serial_number` and attach a new link (or reuse the existing link when the item omits `external_id`). If B already has an active link for `source` with a different `external_id`, conflict `EXTERNAL_ID_MISMATCH`. |
| Asset A | Asset B, A ≠ B | Conflict `IDENTITY_COLLISION`, returning both candidates. |
| None | None | Check soft-deleted rows and asset-tag collisions, then create (in `upsert` mode) or report `skipped` (in `update_only` mode). |

When an item is matched by `serial_number` and has no `external_id`, the
existing source link is reused; if no link exists, a new link is created using
the serial number as its `external_id`. When an item has only `external_id`
and matches, no serial lookup is performed.

### 4.3  Conflict codes

A conflict means the item needs operator attention and writes nothing for that
item. The result's `conflict` object carries `code`, `detail`, and a
`candidates` array where applicable.

| Code | Meaning | Typical resolution |
|---|---|---|
| `IDENTITY_COLLISION` | `external_id` and `serial_number` resolve to two different assets. | Confirm which device record is correct; resolve the duplicate identity before re-sending. |
| `SERIAL_MISMATCH` | `external_id` matches an asset whose recorded serial differs from the payload, or an update provides a different serial. | Correct the source serial or the asset record. |
| `EXTERNAL_ID_MISMATCH` | `serial_number` matches an asset that already has a different active `external_id` for this `source`. | Verify device re-enrollment; change the source `external_id` or retire the old link explicitly. |
| `DUPLICATE_IN_BATCH` | Two or more items share `external_id`, `serial_number`, or `asset_tag`. | Deduplicate the payload before retrying. |
| `SOFT_DELETED_MATCH` | No active match, but the serial or external identity belongs to an archived/soft-deleted asset in this tenant. | Restore the archived asset if appropriate instead of creating a duplicate. |
| `ASSET_TAG_COLLISION` | The requested `asset_tag` is already used in the tenant, including by a soft-deleted asset. | Choose a free tag or resolve the owner; tags are never reissued automatically. |
| `DISPOSED_ASSET_IMMUTABLE` | A matched asset with an active disposal record would be modified (field change, specification patch, or software mutation). | Do not modify disposed hardware; investigate why it is still reporting. |
| `INVALID_STATUS_TRANSITION` | The payload tries to set a `deployed` status, bypass the asset state machine, or move an actively assigned asset off deployed status. | Use checkout/check-in or a valid manual status transition. |
| `CONCURRENT_WRITE` | A concurrent write hit a uniqueness constraint or serialization failure. | Retry the request; the report is safe to inspect and replay. |

A disposed asset that only sends a heartbeat (`facts`, `primary_user_upn`,
`last_seen_at`) is not modified on the asset itself: the link facts are
updated and the result action is `update` with
`"warnings": ["matched_disposed_asset"]`. Any substantive asset, specification
or software change produces `DISPOSED_ASSET_IMMUTABLE`.

### 4.4  Item errors (`action: "error"`)

Item errors are validation failures rather than identity conflicts. They are
reported in `errors[]` and write nothing for that item. Common causes include:

- missing required match key (`external_id` and `serial_number` both absent);
- missing `name` when creating;
- wrong field types, oversized strings, invalid dates/timestamps, non-finite
  numbers or non-object `facts`, or a merged discovery-facts object that
  exceeds the key or byte limits;
- unknown `status`, `asset_role`, `location`, `cost_center`, `category`, or a
  category that contradicts the Asset Type;
- unknown `manufacturer`/`model` without `create_missing_catalog`;
- `specification_patch` validation or rejection failures;
- unknown software publisher when creating a new catalog entry without
  `create_missing_catalog`;
- conflicting publishers for the same new software name in one request.

Some input problems are request-level instead of item-level and are rejected
with `HTTP 400` before any item is processed: a malformed envelope or unknown
key, invalid batch control values, an unknown `default_status`, a `facts`
payload over 100 top-level keys or 64 KiB, or an `installed_software` array
over 2000 entries.

---

## 5  Response contract

### 5.1  Envelope

A processed request returns `HTTP 200` with:

```json
{
  "dry_run": true,
  "source": "jamf",
  "tenant": { "id": 1, "slug": "acme" },
  "atomic": false,
  "summary": {
    "total": 2,
    "created": 0,
    "updated": 1,
    "unchanged": 0,
    "skipped": 0,
    "conflicts": 1,
    "errors": 0,
    "software_upserted": 1,
    "software_removed": 0
  },
  "results": [
    {
      "index": 0,
      "external_id": "jamf-device-4821",
      "serial_number": "SN-EXAMPLE-0001",
      "action": "update",
      "matched_by": "external_id",
      "asset_id": 42,
      "asset_tag": "LAP-0042",
      "changes": {
        "name": { "from": "MBP-Alice-00", "to": "MBP-Alice-01" }
      },
      "specification_changes": {
        "ram_gb": { "from": 16, "to": 36 }
      },
      "facts_updated": ["os_version"],
      "software": { "created": 0, "updated": 1, "unchanged": 0, "removed": 0 },
      "warnings": [],
      "conflict": null,
      "errors": null
    },
    {
      "index": 1,
      "external_id": "jamf-device-9999",
      "serial_number": "SN-COLLISION",
      "action": "conflict",
      "matched_by": null,
      "asset_id": null,
      "asset_tag": null,
      "changes": {},
      "specification_changes": {},
      "facts_updated": [],
      "software": null,
      "warnings": [],
      "conflict": {
        "code": "IDENTITY_COLLISION",
        "detail": "external_id matches Asset #17 while serial_number matches Asset #23.",
        "candidates": [
          { "asset_id": 17, "asset_tag": "LAP-0017", "matched_on": "external_id" },
          { "asset_id": 23, "asset_tag": "LAP-0023", "matched_on": "serial_number" }
        ]
      },
      "errors": null
    }
  ]
}
```

`summary` counts every item by `action` plus `software_upserted`
(`created + updated` across items) and `software_removed`.

### 5.2  Per-item result fields

| Field | Meaning |
|---|---|
| `index` | Zero-based position of the item in the request. |
| `external_id`, `serial_number` | Normalized values from the request (or `null` when omitted); use them to correlate results. |
| `action` | `create`, `update`, `unchanged`, `skipped`, `conflict`, or `error`. |
| `matched_by` | For `update` and `unchanged`: `external_id` or `serial_number`. Otherwise `null`. |
| `asset_id`, `asset_tag` | The matched or created asset. `asset_tag` also previews the allocated/generated tag for a planned create; both are `null` for conflicts without an asset. |
| `changes` | Field-level diff keyed by field name, each with `from` and `to`. On create, planned values appear with `from: null`. |
| `specification_changes` | Specification field-level diff keyed by custom-field key, each with `from` and `to`. |
| `facts_updated` | Sorted names of discovery-fact keys added or changed. On create, all supplied fact keys (and `primary_user_upn`/`primary_user_matched` when applicable) are listed. |
| `software` | Software summary `{created, updated, unchanged, removed}` when `installed_software` was processed; `null` when omitted or `software_sync_mode` is `ignore`. |
| `warnings` | Non-blocking notices; currently `matched_disposed_asset` for heartbeat-only updates to a disposed asset. |
| `conflict` | `{code, detail, candidates}` when `action` is `conflict`; otherwise `null`. Candidates carry `asset_id`, `asset_tag`, and `matched_on`. |
| `errors` | Array of validation messages when `action` is `error`; otherwise `null`. |

### 5.3  HTTP status codes

| Status | When |
|---|---|
| `200 OK` | The request was processed, live or dry-run. With `atomic=false`, individual items may be `conflict` or `error`. |
| `400 Bad Request` | Malformed envelope, unknown fields (including nested item/patch/software keys), invalid `source` or batch-control values, empty or oversized batch, contradictory or invalid `dry_run`, unknown `default_status`, `facts` payload over 100 keys or 64 KiB, `installed_software` over 2000 entries, or an `atomic=true` batch with item validation errors (full per-item report). |
| `401 Unauthorized` | Missing, invalid, expired, or read-only token. |
| `403 Forbidden` | Tenant-group, all-accessible, or unbound request scope, or missing RBAC permissions. |
| `409 Conflict` | `atomic=true` and at least one item is a conflict; the entire batch was rolled back and the per-item report is returned. If the same atomic batch also contains item errors, `409` takes precedence. |
| `429 Too Many Requests` | The caller exceeded the API or endpoint throttle (`discovery_upsert` scope: `120/min` by default, plus the standard `user` throttle). Respect any `Retry-After` response header before retrying. |

Error body shapes:

- **Strict serializer errors** (malformed envelope, unknown keys, wrong
  envelope types, invalid controls, invalid `source`, invalid `dry_run`, batch
  bounds): a JSON object keyed by the offending field(s), for example
  `{"dry_run": ["dry_run must be 'true' or 'false'."]}` or
  `{"source": ["source must match ^[a-z0-9][a-z0-9_-]{1,63}$."]}`.
- **Service input errors** (for example unknown `default_status`, over-limit
  `facts` or `installed_software` payloads): `{"detail": "<first message>",
  "errors": ["<message>", "..."]}`.
- **Authentication, tenant-binding, RBAC and throttle failures**:
  `{"detail": "<message>"}` (for example `Discovery upsert requires a single
  active tenant.`).
- **Atomic item failures**: the normal response envelope with `summary` and
  `results`, returned with `409` for conflicts or `400` for item errors; the
  transaction is rolled back.

---

## 6  Batch options and dry-run semantics

### 6.1  `dry_run`

Set `"dry_run": true` in the body or append `?dry_run=true` to the URL. If
both are supplied, they must agree; a contradiction returns `HTTP 400`. The
query parameter accepts only `true` or `false` (case-insensitive); the body
value must be a JSON boolean.

Dry-run mode executes the same planning and validation path as a live request:

- authentication, tenant binding and RBAC checks run;
- matching, conflict detection, catalog lookup, state-machine checks, disposal
  guards and specification validation run;
- the response has `"dry_run": true` and the exact planned `changes`,
  `specification_changes`, `facts_updated`, `software` counts and conflict
  payloads you would see live.

Dry-run mode makes **no writes**: no assets, links, software rows, custom-field
data or `ObjectChange` records are created or modified, and no
`AssetTagSequence` counter advances (a planned create shows the preview tag in
`asset_tag` and `changes.asset_tag.to`).

Use a dry run to preview a new source integration or a changed mapping before
scheduling the live push.

### 6.2  `mode`

- `"upsert"` (default) — create unmatched assets and update matched assets.
- `"update_only"` — never create; unmatched items report
  `action: "skipped"` and write nothing. Existing matches update normally.

### 6.3  `atomic`

- `false` (default) — each item runs in its own savepoint. A conflict or error
  for one device does not roll back successful items; inspect every result.
- `true` — the whole batch runs in one transaction. If any item is a conflict
  or error, all changes are rolled back and the response contains the full
  per-item report: `HTTP 409` when the cause is a conflict, `HTTP 400` when it
  is a validation error (`409` takes precedence if an atomic batch contains
  both). Use this when a partially applied inventory snapshot would be worse
  than no update.

### 6.4  `software_sync_mode`

The mode only applies when an item supplies `installed_software`; it never
touches software on assets not in the request.

| Mode | Behaviour |
|---|---|
| `"merge"` (default) | Upsert reported `InstalledSoftware` rows (keyed by asset, software catalog entry, and `version_detected`). Leave unreported rows untouched. |
| `"replace"` | Upsert reported rows, then soft-delete prior rows on that asset whose `discovered_by_agent == source` and that are absent from the payload. Rows from manual entry or other sources are never removed. Requires `software.delete_installedsoftware`. |
| `"ignore"` | Ignore `installed_software` entirely; the result's `software` field is `null`. |

An existing `InstalledSoftware` row whose `discovered_by_agent` is blank
(manual entry) keeps that blank value even when a discovery sync updates its
installation date or last-seen timestamp, so a later `replace` sync never
removes it.

Software catalog resolution:

- Software is looked up by name, case-insensitively, in the active tenant
  first and then in the global catalog.
- A missing catalog entry is created **owned by the active tenant** (never as
  a global entry) with `name`, publisher as its manufacturer, and an empty
  canonical `version`. This requires `software.add_software`.
- A missing publisher manufacturer is created only when
  `create_missing_catalog` is `true` and the actor has
  `assets.add_manufacturer`. When `publisher` is omitted for a new catalog
  entry, the manufacturer name `Unknown` is used and the same rule applies.
- Existing catalog entries are reused without requiring `software.add_software`;
  syncing installed rows always requires the installed-software permissions in
  [section 2.2](#22-required-permissions).
- The source slug is stored in `InstalledSoftware.discovered_by_agent`, which
  is what `replace` uses to scope removals.

### 6.5  `create_missing_catalog` and `default_status`

- `create_missing_catalog: false` (default) protects the shared catalog:
  unknown manufacturers, Asset Types and software publishers produce item
  errors. With `true`, missing rows are materialized once per batch (with
  unique slugs) and require `assets.add_manufacturer` and
  `assets.add_assettype`; a new software publisher also requires
  `assets.add_manufacturer`.
- `default_status` is applied only when creating an asset whose item omits
  `status`. Existing assets are never moved to `default_status` by a re-sync.

### 6.6  Idempotency and audit behaviour

Re-sending an identical payload matches the existing link, computes empty
diffs, and returns `action: "unchanged"` with
`changes: {}`, `specification_changes: {}`, `facts_updated: []`, and software
counts reporting unchanged rows. Only `AssetDiscoveryLink.last_seen_at`
changes; it is excluded from change logging, so frequent heartbeats do not
create audit noise. Real asset field, link fact, specification and software
mutations are audit-logged through the canonical model and specification
services.

Resending an identical request after a `CONCURRENT_WRITE` conflict is safe;
after fixing a conflict or validation error, resend only the corrected items.

---

## 7  Limits

| Limit | Value |
|---|---|
| Items per request | 1–200 (or the deployment's `ITAMBOX_DISCOVERY_MAX_BATCH_SIZE`, documented in the [installation reference](../operations/installation.md)); larger batches are rejected with `HTTP 400` |
| `installed_software` entries per item | 2,000; a larger array rejects the request with `HTTP 400` |
| `facts` top-level keys | 100 per payload and for the merged result; an over-limit payload is `HTTP 400`, an over-limit merged result is an item error |
| `facts` serialized size | 64 KiB (65,536 bytes) per payload and for the merged result; same error distinction as above |
| `source` length / pattern | 2–64 characters, `^[a-z0-9][a-z0-9_-]{1,63}$` |
| String lengths | `external_id`, `name`, `manufacturer`, `model`, `primary_user_upn`: 255; `serial_number`: 100; `asset_tag`: 50; `category`, `asset_role`, `status`, `location`, `cost_center`: 100; software `name`/`publisher`: 255; software `version`: 100 |
| Throttle | `discovery_upsert` scope: `120/min` per authenticated user by default, plus the standard `user` throttle (`1000/hour`); exceeding either returns `HTTP 429` |
| Job granularity | Synchronous request; keep batches small enough for the request timeout and throttle budget |

Fields must be finite JSON values. Booleans, integers, strings, arrays and
nested objects are accepted in `facts`; non-finite floats, non-string keys and
non-JSON values are rejected.

---

## 8  Copy-pasteable examples

All examples use placeholder values only. Set the URL and token in the
environment (or replace them with your own secret manager); never commit a real
token, password, tenant name, serial number or customer data to a repository or
ticket. The examples assume the service account has the permissions from
[section 2.2](#22-required-permissions) and set `create_missing_catalog: true`
so that the placeholder manufacturer and model are created if missing. Remove
that option when the catalog entries already exist.

### 8.1  curl: dry-run preview

```bash
export ITAMBOX_URL="https://itambox.example.com"
export ITAMBOX_TOKEN="<write-enabled-api-token>"

curl --fail-with-body --silent --show-error \
  --request POST \
  --header "Authorization: Token ${ITAMBOX_TOKEN}" \
  --header "Content-Type: application/json" \
  --url "${ITAMBOX_URL}/api/assets/discovery/upsert/?dry_run=true" \
  --data @- <<'JSON'
{
  "source": "curl-example",
  "dry_run": true,
  "mode": "upsert",
  "software_sync_mode": "merge",
  "create_missing_catalog": true,
  "items": [
    {
      "external_id": "curl-device-0001",
      "serial_number": "SN-EXAMPLE-0001",
      "asset_tag": "LAP-EXAMPLE-0001",
      "name": "MBP-Example-01",
      "manufacturer": "Example Maker",
      "model": "Example Laptop 14",
      "status": "available",
      "primary_user_upn": "user@example.com",
      "last_seen_at": "2026-12-24T20:15:00Z",
      "facts": {
        "os_name": "ExampleOS",
        "os_version": "15.2",
        "ip_address": "192.0.2.10"
      },
      "installed_software": [
        {
          "name": "Example Browser",
          "publisher": "Example Publisher",
          "version": "131.0.0",
          "install_date": "2026-06-12",
          "last_seen_at": "2026-12-24T20:15:00Z"
        }
      ]
    }
  ]
}
JSON
```

The same command runs live when you remove `?dry_run=true` and set
`"dry_run": false` (or omit it). Add `--dump-header -` to inspect response
headers such as `Retry-After` on `429`.

### 8.2  curl: atomic live update with software replace

```bash
export ITAMBOX_URL="https://itambox.example.com"
export ITAMBOX_TOKEN="<write-enabled-api-token>"

curl --fail-with-body --silent --show-error \
  --request POST \
  --header "Authorization: Token ${ITAMBOX_TOKEN}" \
  --header "Content-Type: application/json" \
  --url "${ITAMBOX_URL}/api/assets/discovery/upsert/" \
  --data @- <<'JSON'
{
  "source": "curl-example",
  "atomic": true,
  "mode": "update_only",
  "software_sync_mode": "replace",
  "items": [
    {
      "external_id": "curl-device-0001",
      "name": "MBP-Example-01-Renamed",
      "facts": { "os_version": "15.3" },
      "installed_software": [
        {
          "name": "Example Browser",
          "version": "132.0.0",
          "last_seen_at": "2026-12-24T21:00:00Z"
        }
      ]
    }
  ]
}
JSON
```

### 8.3  PowerShell

```powershell
$ItamboxUrl = "https://itambox.example.com"
# Provide the token from an environment variable or secret store; never hard-code it.
$headers = @{ Authorization = "Token $env:ITAMBOX_TOKEN" }

$payload = @{
    source                 = "powershell-example"
    dry_run                = $true
    mode                   = "upsert"
    software_sync_mode     = "merge"
    create_missing_catalog = $true
    items                  = @(
        @{
            external_id      = "ps-device-0001"
            serial_number    = "SN-EXAMPLE-0001"
            name             = "Win-Example-01"
            manufacturer     = "Example Maker"
            model            = "Example Notebook 14"
            status           = "available"
            last_seen_at     = "2026-12-24T20:15:00Z"
            facts            = @{
                os_name    = "ExampleOS"
                os_version = "15.2"
            }
            installed_software = @(
                @{
                    name       = "Example Browser"
                    publisher  = "Example Publisher"
                    version    = "131.0.0"
                    install_date = "2026-06-12"
                }
            )
        }
    )
} | ConvertTo-Json -Depth 10

try {
    Invoke-RestMethod `
        -Method Post `
        -Uri "$ItamboxUrl/api/assets/discovery/upsert/?dry_run=true" `
        -Headers $headers `
        -ContentType "application/json" `
        -Body $payload
}
catch {
    # Non-2xx responses (400/401/403/409/429) throw; print the response body for the item report.
    $_.ErrorDetails.Message
    throw
}
```

Use `$env:ITAMBOX_TOKEN = (Read-Host -AsSecureString | ConvertFrom-SecureString -AsPlainText)`
only in an interactive session or load it from your secret store in the runner.
For a live run, remove the query parameter and set `dry_run = $false`.

### 8.4  Ansible

```yaml
- name: Preview discovery upsert in ITAMbox
  ansible.builtin.uri:
    url: "{{ itambox_url }}/api/assets/discovery/upsert/?dry_run=true"
    method: POST
    headers:
      Authorization: "Token {{ itambox_api_token }}"
    body_format: json
    body:
      source: ansible-example
      dry_run: true
      mode: upsert
      software_sync_mode: merge
      create_missing_catalog: true
      items:
        - external_id: "ansible-{{ inventory_hostname }}"
          serial_number: "{{ ansible_serial_number | default('SN-EXAMPLE-0001') }}"
          name: "{{ inventory_hostname }}"
          manufacturer: Example Maker
          model: Example Notebook 14
          status: available
          last_seen_at: "{{ ansible_date_time.iso8601 }}"
          facts:
            os_name: "{{ ansible_facts.distribution | default('ExampleOS') }}"
            os_version: "{{ ansible_facts.distribution_version | default('0') }}"
    status_code: [200]
    return_content: true
  no_log: true   # keeps the token and device facts out of Ansible logs
  register: itambox_preview
```

Store `itambox_api_token` in Ansible Vault or an environment lookup, not in
plain-text inventory. Inspect `itambox_preview.json.summary` and each result's
`action` before removing `dry_run` for the live task.

### 8.5  Jamf-style payload

Map Jamf device records to the endpoint's shape in your integration script.
The values below are illustrative placeholders:

```json
{
  "source": "jamf",
  "dry_run": false,
  "software_sync_mode": "replace",
  "create_missing_catalog": true,
  "items": [
    {
      "external_id": "jamf-device-4821",
      "serial_number": "SN-EXAMPLE-0001",
      "name": "MBP-Example-01",
      "manufacturer": "Apple",
      "model": "MacBook Pro 14",
      "status": "available",
      "primary_user_upn": "user@example.com",
      "last_seen_at": "2026-12-24T20:15:00Z",
      "facts": {
        "jamf_management_id": "4821",
        "os_name": "macOS",
        "os_version": "15.2",
        "mdm_enrolled": true,
        "ip_address": "192.0.2.10"
      },
      "installed_software": [
        {
          "name": "Example Browser",
          "publisher": "Example Publisher",
          "version": "131.0.0",
          "install_date": "2026-06-12",
          "last_seen_at": "2026-12-24T20:15:00Z"
        }
      ]
    }
  ]
}
```

`primary_user_upn` populates the read-only holder hint; it does not check the
asset out. If the target asset should stay available on creation, keep
`status: "available"`. Use `software_sync_mode: "replace"` only when the Jamf
payload contains the **complete** inventory for that device and the source has
`software.delete_installedsoftware`; otherwise use `"merge"`.

### 8.6  NinjaOne-style payload

The same contract accepts a NinjaOne-style mapping, for example with its
numeric device identifier in `external_id` and RMM facts on the link:

```json
{
  "source": "ninjaone",
  "dry_run": false,
  "mode": "upsert",
  "atomic": false,
  "software_sync_mode": "merge",
  "create_missing_catalog": true,
  "items": [
    {
      "external_id": "ninja-device-9001",
      "serial_number": "SN-EXAMPLE-0002",
      "name": "WIN-EXAMPLE-02",
      "manufacturer": "Example Maker",
      "model": "Example Notebook 14",
      "status": "available",
      "last_seen_at": "2026-12-24T20:15:00Z",
      "facts": {
        "ninjaone_device_id": "9001",
        "os_name": "ExampleOS",
        "os_version": "15.2",
        "rmm_agent_version": "1.2.3",
        "public_ip": "192.0.2.20"
      },
      "installed_software": [
        {
          "name": "Example Browser",
          "version": "131.0.0"
        }
      ]
    }
  ]
}
```

Run the NinjaOne feed first with `"dry_run": true` and inspect conflicts such
as `ASSET_TAG_COLLISION` or `IDENTITY_COLLISION` before scheduling it. A batch
containing one bad device returns `200` with `conflicts`/`errors` counts in
non-atomic mode; monitor those counters in your automation and alert when they
are non-zero.

---

## 9  Operational notes and follow-ups

- **Source names are namespaces.** Use a stable lowercase `source` per
  integration (for example `jamf`, `ninjaone`, `ansible`) and keep it stable
  across syncs; changing it looks like a new source and creates new links.
- **Tenant scope is explicit per request.** A token is bound to one tenant;
  run a separate job and token per tenant. Never send another tenant's tenant
  slug in the payload — the endpoint ignores no tenant selector and rejects
  unbound or multi-tenant scopes.
- **Conflicts are not retried automatically.** Treat `conflict` results as an
  operator queue. `CONCURRENT_WRITE` is the one transient code worth retrying
  after a short backoff.
- **The built-in Intune connector is separate.** The Microsoft Intune sync
  described in [Discovery sync](discovery-sync.md) currently writes through
  its own pipeline; it is not the push endpoint. Follow-up work to align that
  connector with the generic upsert service is tracked in #1260.
- **Non-upsert fallback.** If your environment cannot call the endpoint, the
  lookup-then-create recipe in [Discovery sync](discovery-sync.md#2-generic-push-from-anything-recipe)
  remains available, but it is not atomic and can race; prefer this endpoint
  for new integrations.

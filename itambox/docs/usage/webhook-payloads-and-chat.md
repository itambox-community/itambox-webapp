# Webhook Payloads & Chat Adapters

A [Webhook Endpoint](webhooks-and-automation.md#webhook-endpoints) can control
both **what object context** a delivery includes and **which wire format** it
uses. The generic envelope remains version 1, and the default configuration
keeps the exact metadata-only behavior of existing 1.x endpoints.

Two independent endpoint settings select the behavior:

| Setting | Values | Default | Purpose |
|---|---|---|---|
| `payload_profile` | `metadata`, `summary`, `detailed` | `metadata` | Amount of curated object snapshot included in the payload |
| `payload_format` | `auto`, `standard`, `slack`, `teams` | `auto` | Wire body: standard v1 envelope, Slack Block Kit, or Microsoft Teams Adaptive Card |

`payload_profile` and `payload_format` are available on the Webhook Endpoint
form and REST API. Each delivery snapshots both settings into
`target_payload_profile` and `target_payload_format`, so editing an endpoint
changes new deliveries only.

---

## Version 1 envelope compatibility

The top-level webhook envelope fields are unchanged:

`schema_version`, `event_id`, `delivery_id`, `attempt`, `tenant`, `event`,
`model`, `object_id`, `timestamp`, and `data`.

- `schema_version` stays the integer `1`.
- `payload_profile: metadata` is the default and produces the exact 1.x
  metadata payload in `data` (`app_label`, `model_name`, and `tenant_scope`).
- `summary` and `detailed` are explicit opt-ins. They add members inside the
  existing `data` object; they do not add top-level envelope keys.
- Existing consumers that validate the frozen top-level field set can keep
  using it unchanged. Consumers must tolerate additional members inside
  `data`, as the v1 compatibility policy already requires.
- `payload_profile` and `payload_format` values are open enums: a minor release
  may add a value, and consumers must treat an unrecognized value as opaque
  rather than failing.
- Slack Block Kit and Microsoft Teams Adaptive Card bodies are supported
  platform formats rather than the generic v1 envelope. Do not validate chat
  payloads against the v1 field set.

Standard v1 deliveries to a Webhook Endpoint with a **Secret** include the
`X-Hub-Signature-256` header described under
[HMAC signature verification](webhooks-and-automation.md#hmac-signature-verification).
Slack and Teams chat payloads do not include that signature header; protect
the provider-issued webhook URL as a credential.

### Payload profiles

| Profile | `data` contents |
|---|---|
| `metadata` | The 1.x metadata block only: `app_label`, `model_name`, and `tenant_scope`. No object snapshot. |
| `summary` | The metadata members plus `snapshot_profile`, `object_url` when available, a curated `object` block with identity and key operational fields, and a `changes` block for recorded field transitions. |
| `detailed` | The summary content plus curated secondary operational metadata where the model provides it, such as location, manufacturer, model, purchase and warranty dates, tags, and holder display name. |

#### Metadata example (default)

```json
{
  "schema_version": 1,
  "event_id": 4242,
  "delivery_id": "550e8400-e29b-41d4-a716-446655440000",
  "attempt": 1,
  "tenant": 7,
  "event": "update",
  "model": "assets.asset",
  "object_id": 42,
  "timestamp": "2026-12-25T10:00:00+00:00",
  "data": {
    "app_label": "assets",
    "model_name": "asset",
    "tenant_scope": "tenant"
  }
}
```

#### Summary example

With `payload_profile: summary` and `ITAMBOX_BASE_URL=https://itam.example.com`,
the `data` block is:

```json
"data": {
  "app_label": "assets",
  "model_name": "asset",
  "tenant_scope": "tenant",
  "snapshot_profile": "summary",
  "object_url": "https://itam.example.com/assets/assets/42/",
  "object": {
    "id": 42,
    "display": "AST-00042 — ThinkPad X1 Carbon",
    "asset_tag": "AST-00042",
    "name": "ThinkPad X1 Carbon",
    "serial": "PF3ABC12",
    "status": {"slug": "deployed", "name": "Deployed"},
    "asset_type": {"slug": "laptop", "name": "Laptop"},
    "category": {"slug": "workstations", "name": "Workstations"},
    "tenant": {"id": 3, "slug": "acme", "name": "Acme Corp"}
  },
  "changes": {
    "status": {"from": "in-stock", "to": "deployed"}
  }
}
```

The exact keys in `object` are model-specific. Models without a curated
projector fall back to a minimal identity block containing `id` and `display`.

### Curated snapshot contents and limits

Snapshots use explicit per-model allowlist projectors and are deliberately
narrow:

- The serializer output of an object is never used to build a snapshot.
- Secrets, credentials, encrypted values (`enc$...`), license product keys,
  endpoint secrets and headers, notification channel configuration, and fields
  excluded from change logging are never included.
- Only allowlisted identity and operational fields are captured. Snapshots
  never include arbitrary object fields or related collections.
- Snapshots are captured only when an eligible rule needs them. The ordinary
  metadata fast path does not capture an object snapshot.
- A snapshot has a hard serialized size cap. When the cap is reached, optional
  detail fields are deterministically truncated or omitted; identity and core
  fields are retained.
- A snapshot inherits the event's own tenant. A tenant-scoped endpoint never
  receives another tenant's event or snapshot. A delivery verifies that the
  event and delivery belong to the same tenant before attaching snapshot data.
- Snapshot content is never written to logs or to `WebhookDelivery.error_message`.

### Webhook endpoint fields

| Field | Description |
|---|---|
| **Payload Profile** / `payload_profile` | Curated snapshot depth: `Metadata` (default), `Summary`, or `Detailed`. |
| **Payload Format** / `payload_format` | Wire format: `Auto` (default), `Standard`, `Slack Block Kit`, or `Microsoft Teams (Adaptive Card)`. Explicit values support custom hosts and Slack-compatible relays. |

The legacy UI-only **Payload Preset** selector is replaced by these two
settings; presets are not payload templates and cannot override the delivered
body.

---

## Payload formats

| Format | Body | Automatic detection in `auto` mode |
|---|---|---|
| `auto` | Chooses a chat adapter when the URL matches a recognized provider host; otherwise the standard v1 envelope. | See the host rules below. |
| `standard` | Generic v1 webhook envelope. | Default when no chat host matches. |
| `slack` | Slack Block Kit message. | `hooks.slack.com`. |
| `teams` | Microsoft Teams Adaptive Card v1.4 message. | `*.webhook.office.com`, `outlook.office.com` webhook paths, Microsoft Teams Workflows hosts `*.logic.azure.com` with a `/workflows/` path, and `*.environment.api.powerplatform.com`. |

`auto` preserves host-based detection for Slack and Teams incoming webhooks
and recognizes modern Microsoft Teams Workflows (Power Automate) endpoints. Use
an explicit `payload_format` when the destination is a custom or regional host,
a Slack-compatible relay such as Mattermost, Rocket.Chat, or n8n, or a
Microsoft Teams Workflows URL outside the recognized patterns.

### Standard format

`payload_format: standard` sends the v1 envelope shown above. Combine it with
`metadata`, `summary`, or `detailed` to choose the `data` content.

### Microsoft Teams Adaptive Cards

`payload_format: teams` sends a Microsoft Teams Adaptive Card v1.4 message
compatible with Teams Workflows (Power Automate) and incoming webhooks:

```json
{
  "type": "message",
  "attachments": [
    {
      "contentType": "application/vnd.microsoft.card.adaptive",
      "contentUrl": null,
      "content": {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
          {"type": "TextBlock", "text": "Asset updated", "weight": "Bolder", "size": "Medium"},
          {"type": "TextBlock", "text": "Status changed from in-stock to deployed.", "wrap": true, "isSubtle": true},
          {
            "type": "FactSet",
            "facts": [
              {"title": "Model", "value": "assets.asset"},
              {"title": "Action", "value": "update"},
              {"title": "Object ID", "value": "42"},
              {"title": "Tenant", "value": "Acme Corp"}
            ]
          }
        ],
        "actions": [
          {"type": "Action.OpenUrl", "title": "View in ITAMbox", "url": "https://itam.example.com/assets/assets/42/"}
        ]
      }
    }
  ]
}
```

The card body contains a title block, a summary/change description, a `FactSet`
of structured fields, and a muted footer with event context. The top-level
keys are kept strictly to `type` and `attachments` so strict Teams Workflows
triggers accept the payload. `Action.OpenUrl` is included only when a validated
`http(s)` deep link is available.

### Slack Block Kit

`payload_format: slack` sends a Slack Block Kit message with a plain `text`
fallback for notifications and accessibility:

```json
{
  "text": "Asset update: status changed to deployed (AST-00042)",
  "blocks": [
    {"type": "header", "text": {"type": "plain_text", "text": "Asset updated"}},
    {
      "type": "section",
      "fields": [
        {"type": "mrkdwn", "text": "*Model:*\nassets.asset"},
        {"type": "mrkdwn", "text": "*Action:*\nupdate"},
        {"type": "mrkdwn", "text": "*Status:*\ndeployed"},
        {"type": "mrkdwn", "text": "*Tenant:*\nAcme Corp"}
      ]
    },
    {"type": "section", "text": {"type": "mrkdwn", "text": "Status changed from in-stock to deployed."}},
    {
      "type": "actions",
      "elements": [
        {
          "type": "button",
          "text": {"type": "plain_text", "text": "View in ITAMbox"},
          "url": "https://itam.example.com/assets/assets/42/"
        }
      ]
    },
    {"type": "context", "elements": [{"type": "mrkdwn", "text": "event 4242 · 2026-12-25T10:00:00+00:00"}]}
  ]
}
```

Block Kit fields:

- The header is plain text and truncated to Slack's 150-character limit.
- The structured section shows up to 10 facts in a two-column `mrkdwn` grid.
  Slack `mrkdwn` special characters (`&`, `<`, `>`) in data values are escaped.
- A summary/change section and a context footer carry additional event context.
- The URL button appears only when a validated `http(s)` deep link is available.

### Alert notifications through channels

The same card builder powers Slack and Microsoft Teams **Notification
Channels** used by [Alert Rules](alerts-and-notifications.md#alert-rules).
Slack channels receive Block Kit messages and Teams channels receive Adaptive
Cards instead of legacy card payloads. Alert cards include severity, rule name,
tenant, alert type, and the affected record, plus a deep link when
`ITAMBOX_BASE_URL` is configured. Notification Channels use the Slack/Teams
adapter for their channel type and do not expose a per-channel
`payload_format`.

All outbound chat deliveries, including alert notifications and event-rule
webhooks, go through the same SSRF-hardened pinned transport. Redirects are not
followed.

---

## Deep links with `ITAMBOX_BASE_URL`

Link buttons in Slack, Teams, and standard summary/detailed payloads use
`object_url`, built from `settings.ITAMBOX_BASE_URL` plus the object's
`get_absolute_url()`.

- Configure `ITAMBOX_BASE_URL` as an absolute `http(s)` URL without a trailing
  slash, for example `https://itam.example.com`; see
  [Public base URL](../operations/installation.md#222-public-base-url).
- When `ITAMBOX_BASE_URL` is unset, or the model has no routable detail URL,
  `object_url` is omitted and chat messages omit the link button.
- Only validated `http(s)` URLs on the configured base origin are used for
  `Action.OpenUrl` and Slack buttons.

---

## Delivery snapshots, test sends, and redelivery

Delivery target state is immutable per delivery. When a delivery row is
created, ITAMbox snapshots the target URL, method, headers, secret, retry
settings, `target_payload_profile`, and `target_payload_format`. Endpoint edits
or secret rotation apply to new deliveries only; an already created delivery
keeps the profile and format it started with.

- **Object snapshots** are captured at event emission and stored with the
  event. Redelivery replays the event's immutable snapshot at the delivery's
  snapshotted profile; it does not re-read a live, mutated, or deleted object.
  Normal redelivery availability rules still apply: the source event must be
  retained, or the delivery must be a test send.
- **Redelivery** creates a new delivery record with a new `delivery_id`, copies
  the target snapshot (including profile and format), and links to the source
  through `redelivered_from`. The original delivery's status, attempt count,
  and error remain unchanged. A redelivered test send remains marked as a test
  send.
- **Test sends** use the endpoint's normal retry policy and appear in delivery
  history. A test send to a `metadata` endpoint sends the normal v1 `test`
  envelope with minimal metadata (`event: "test"`, model `extras.WebhookEndpoint`).
  A test send to a `summary` or `detailed` endpoint emits a synthetic sample
  object and never reads real tenant data.
- **No snapshot leakage**: snapshot contents are never written to worker logs
  or to `WebhookDelivery.error_message`.

---

## Setting up Slack and Microsoft Teams

### Microsoft Teams Workflows (Power Automate)

1. In the target Teams channel, create a workflow using the **Post to a channel
   when a webhook request is received** trigger (Power Automate) and copy the
   generated webhook URL.
2. In ITAMbox, create a **Webhook Endpoint** with that URL. Supported Workflows
   hosts on `*.logic.azure.com` with `/workflows/` and
   `*.environment.api.powerplatform.com` are detected automatically with
   `payload_format: auto`. Select `Microsoft Teams (Adaptive Card)` explicitly
   for a custom or regional host.
3. Choose the `payload_profile` depth you need and link the endpoint to an
   enabled [Event Rule](webhooks-and-automation.md#event-rules).
4. Use **Send test webhook** on the endpoint and check the Teams channel for the
   Adaptive Card. If the workflow rejects the message, confirm the trigger
   accepts Adaptive Cards v1.4 and that the host is detected as Teams (set
   `payload_format: teams` when in doubt).

### Slack Incoming Webhooks and relays

1. Create an **Incoming Webhook** for the target Slack channel and copy its URL.
2. Create a **Webhook Endpoint** with that URL. `hooks.slack.com` is detected
   automatically; select `Slack Block Kit` explicitly for Slack-compatible
   relays such as Mattermost, Rocket.Chat, or n8n.
3. Choose the `payload_profile` depth you need and link the endpoint to an
   enabled [Event Rule](webhooks-and-automation.md#event-rules).
4. Use **Send test webhook** and verify the Block Kit message and any deep-link
   button (`ITAMBOX_BASE_URL` required).

---

## Troubleshooting

**My existing endpoint payloads changed after the upgrade**

: They should not. The default `payload_profile` is `metadata` and the default
  `payload_format` is `auto`, which reproduces the existing behavior. Check the
  endpoint's stored values and that the destination URL is not classified as a
  chat host unintentionally.

**Summary or detailed payload has no object data**

: Confirm the endpoint's `payload_profile` is `summary` or `detailed`, then
  inspect the recorded event. Redeliveries replay the original snapshot, so an
  old delivery keeps its captured data. Models without a curated projector only
  emit the minimal `id` and `display` identity block, and snapshots over the
  size cap omit optional detail fields.

**No link button appears in Slack or Teams**

: Set `ITAMBOX_BASE_URL` to the public absolute `http(s)` URL of the deployment
  without a trailing slash and create a new event. The model must have a
  routable detail view. Existing deliveries and redeliveries keep the snapshot
  and link behavior they started with.

**Teams rejects the message or renders an empty card**

: Use an explicit `payload_format: teams` for custom or regional Workflows
  hosts. Confirm the workflow uses a webhook-request trigger that accepts
  Adaptive Cards v1.4; the payload's top-level keys are intentionally limited
  to `type` and `attachments`.

**A Slack-compatible relay receives the standard JSON envelope**

: `auto` only detects `hooks.slack.com`. Set `payload_format: slack` explicitly
  on the endpoint for Mattermost, Rocket.Chat, n8n, or another relay.

**Redelivery used an old profile or converted my payload unexpectedly**

: This is the immutable target snapshot working as intended. The redelivery
  copies the original delivery's `target_payload_profile` and
  `target_payload_format` and replays the event's original snapshot. Change the
  endpoint and trigger a new event for new settings.

**A test send does not contain real object data**

: Test sends for `summary` and `detailed` endpoints deliberately use a
  synthetic sample object so that testing never discloses tenant data. Use a
  temporary Event Rule on a low-traffic model if you need to inspect a real
  event payload.

**The snapshot contains secrets or arbitrary fields**

: Snapshots only contain allowlisted curated fields; secrets, encrypted values,
  product keys, endpoint headers, notification channel configuration, and
  change-log-excluded fields are excluded by design. Use `object_url` to fetch
  the full record through normal authorization.

---

## Related documentation

- [Webhooks & Automation](webhooks-and-automation.md) - endpoints, event
  rules, delivery tracking, retries, HMAC verification, and redelivery
- [Event Rule Conditions](event-rule-conditions.md) - structured rule filters
  and legacy migration
- [Alerts & Notifications](alerts-and-notifications.md) - alert rules and
  notification channels
- [Compatibility policy for 1.x](../policies/compatibility.md) - wire versioning
  and envelope guarantees

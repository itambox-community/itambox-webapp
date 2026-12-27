# Webhook Payloads & Chat Adapters

A [Webhook Endpoint](webhooks-and-automation.md#webhook-endpoints) controls
both the object context in a standard JSON delivery and the wire format sent to
the destination. The default configuration preserves the metadata-only 1.x
standard envelope.

| Endpoint setting | Values | Default | Purpose |
|---|---|---|---|
| `payload_profile` | `metadata`, `summary`, `detailed` | `metadata` | Depth of the curated object data added to the standard envelope's `data` block |
| `payload_format` | `auto`, `standard`, `slack`, `teams` | `auto` | Wire body: standard v1 envelope, Slack Block Kit, or Microsoft Teams Adaptive Card |

Both settings are available on the Webhook Endpoint form and REST API. Each
delivery snapshots them as `target_payload_profile` and
`target_payload_format`; later endpoint edits do not change an existing
delivery, its retries, or its redeliveries.

The frozen envelope and compatibility contract is documented under
[Payload format](webhooks-and-automation.md#payload-format) and
[Envelope version and compatibility](webhooks-and-automation.md#envelope-version-and-compatibility).
This page adds operational examples, setup steps, and delivery semantics.

---

## Standard envelope and payload profiles

The standard v1 top-level fields remain `schema_version`, `event_id`,
`delivery_id`, `attempt`, `tenant`, `event`, `model`, `object_id`, `timestamp`,
and `data`.

- `schema_version` stays the integer `1`.
- The default `metadata` profile keeps the 1.x `data` metadata:
  `app_label`, `model_name`, and `tenant_scope`.
- `summary` and `detailed` are explicit opt-ins. They add members inside
  `data`, never new top-level envelope fields.
- `payload_profile` and `payload_format` are open enums. Consumers must treat
  an unrecognized value as opaque rather than rejecting the whole document.
- Slack and Teams bodies are vendor-specific formats, not generic v1
  envelopes. Do not validate them against the standard envelope's field set.

| Profile | Standard JSON `data` contents |
|---|---|
| `metadata` | Only the 1.x metadata members. No `object`, `changes`, or `object_url` members are added. |
| `summary` | Metadata plus `snapshot_profile`, `object` with identity and key operational fields, `changes` for recorded transitions, `object_url` when available, and `truncated: true` when the size cap required omissions. |
| `detailed` | The summary content plus secondary operational fields allowed by the model's curated projector. Summary deliveries filter those secondary fields out. |

For example, a summary delivery for an asset can contain this `data` block:

```json
{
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

The exact object keys are model-specific. Models without a curated projector
fall back to a minimal identity block containing `id` and `display` when those
values are available. Detailed projectors can add fields such as location,
manufacturer, model, supplier, purchase or in-service dates, and tags where the
model provides them.

The profile controls the standard JSON `data` block; it is not a chat-card
template. Chat formats render facts from the event's curated snapshot when one
is available and fall back to identity metadata otherwise. `action_config`
cannot override either endpoint setting.

### Snapshot curation and limits

Snapshots use explicit per-model allowlist projectors:

- Domain serializer output, custom-field data, arbitrary related collections,
  secrets, credentials, encrypted values shaped like `enc$...`, license product
  keys, endpoint secrets and headers, notification channel configuration, and
  change-log-excluded fields are never included.
- A snapshot is captured inside the transaction that emits the event, but only
  when an eligible active rule needs it: a non-metadata standard profile or a
  chat format selected explicitly or through `auto` host detection. The
  ordinary metadata-only standard fast path does not capture one.
- The event owns the immutable snapshot. Worker retries, later object edits,
  and deletion of the source object do not rewrite it.
- Snapshot attachment verifies that the event and delivery belong to the same
  tenant. Cross-tenant rule/endpoint links remain rejected; only platform
  administrators can configure system-wide endpoints.
- The serialized snapshot is capped at 16 KiB (16,384 bytes). Optional fields
  are dropped deterministically until it fits, and the payload carries
  `"truncated": true` when omissions were necessary.
- Snapshot contents are never written to worker logs or to
  `WebhookDelivery.error_message`.

---

## Payload formats and chat cards

| Format | Body | Automatic detection in `auto` mode |
|---|---|---|
| `auto` | Uses a recognized chat host, otherwise the standard v1 envelope. | See the host rules below. |
| `standard` | Generic v1 webhook envelope with the selected payload profile. | Fallback when no chat host matches. |
| `slack` | Slack Block Kit message. | `hooks.slack.com`. |
| `teams` | Microsoft Teams Adaptive Card v1.4 message. | `webhook.office.com` and its subdomains, `outlook.office.com` paths beginning `/webhook`, `logic.azure.com` and its subdomains with `/workflows/` in the path, and `environment.api.powerplatform.com` and its subdomains. |

Use an explicit `slack` or `teams` value for custom or regional hosts and
Slack-compatible relays such as Mattermost, Rocket.Chat, or n8n. Host
detection selects a payload format only; it is not a security control.

Standard deliveries with an endpoint **Secret** include the
`X-Hub-Signature-256` header described under
[HMAC signature verification](webhooks-and-automation.md#hmac-signature-verification).
Slack and Teams requests do not include that header. Protect the
provider-issued webhook URL as a credential. All formats use the same
SSRF-hardened pinned transport, and redirects are not followed.

### Microsoft Teams Adaptive Cards

`payload_format: teams` sends an Adaptive Card v1.4 envelope whose top-level
keys are strictly `type` and `attachments`. The card contains a bold title, an
optional subtle summary, a `FactSet` with up to 20 facts, an optional muted
footer, and an `Action.OpenUrl` action only when a valid deep link is available:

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
          {
            "type": "TextBlock",
            "text": "Event: update on asset (ID: 42)",
            "weight": "Bolder",
            "size": "Medium",
            "wrap": true
          },
          {
            "type": "TextBlock",
            "text": "AST-00042 — ThinkPad X1 Carbon",
            "isSubtle": true,
            "wrap": true
          },
          {
            "type": "FactSet",
            "facts": [
              {"title": "Action", "value": "update"},
              {"title": "Status", "value": "in-stock → deployed"},
              {"title": "Asset tag", "value": "AST-00042"},
              {"title": "Tenant", "value": "Acme Corp"}
            ]
          },
          {
            "type": "TextBlock",
            "text": "Event 4242 · 2026-12-25T10:00:00+00:00",
            "isSubtle": true,
            "size": "Small",
            "wrap": true
          }
        ],
        "actions": [
          {
            "type": "Action.OpenUrl",
            "title": "View in ITAMbox",
            "url": "https://itam.example.com/assets/assets/42/"
          }
        ]
      }
    }
  ]
}
```

### Slack Block Kit

`payload_format: slack` sends a top-level `text` fallback followed by a header,
a fact grid with up to 10 fields, an optional summary, an optional URL button,
and an optional context footer. Fact labels and values are bounded, and Slack
`mrkdwn` special characters (`&`, `<`, `>`) are escaped:

```json
{
  "text": "Event: update on asset (ID: 42) — AST-00042 — ThinkPad X1 Carbon",
  "blocks": [
    {
      "type": "header",
      "text": {"type": "plain_text", "text": "Event: update on asset (ID: 42)"}
    },
    {
      "type": "section",
      "fields": [
        {"type": "mrkdwn", "text": "*Action:*\nupdate"},
        {"type": "mrkdwn", "text": "*Status:*\nin-stock → deployed"},
        {"type": "mrkdwn", "text": "*Asset tag:*\nAST-00042"},
        {"type": "mrkdwn", "text": "*Tenant:*\nAcme Corp"}
      ]
    },
    {
      "type": "section",
      "text": {"type": "mrkdwn", "text": "AST-00042 — ThinkPad X1 Carbon"}
    },
    {
      "type": "actions",
      "elements": [
        {
          "type": "button",
          "text": {"type": "plain_text", "text": "View in ITAMbox"},
          "url": "https://itam.example.com/assets/assets/42/",
          "action_id": "itambox_view_object"
        }
      ]
    },
    {
      "type": "context",
      "elements": [
        {"type": "mrkdwn", "text": "Event 4242 · 2026-12-25T10:00:00+00:00"}
      ]
    }
  ]
}
```

For event deliveries, the title is `Event: <action> on <model> (ID: <id>)`.
Facts begin with `Action`, followed by recorded changes and curated object
fields; duplicate labels are omitted. If no snapshot facts are available, the
card uses `Model`, `Action`, `Object ID`, and `Tenant` instead. The footer
contains the event ID and timestamp for an event delivery, or the delivery ID
and timestamp for a test send.

---

## Deep links with `ITAMBOX_BASE_URL`

Standard summary/detailed payloads can include an `object_url` member, and
chat cards can use the same URL for a button or action. It is built from
`settings.ITAMBOX_BASE_URL` plus the object's `get_absolute_url()`.

- Configure `ITAMBOX_BASE_URL` as an absolute `http(s)` URL without a trailing
  slash, for example `https://itam.example.com`; see
  [Public base URL](../operations/installation.md#222-public-base-url).
- When the base URL is unset or invalid, or the model has no routable detail
  URL, `object_url` is omitted and chat messages omit the link button/action.
- Deep links must be absolute `http(s)` URLs with a hostname and are limited to
  2,000 characters.
- The URL is captured with the event snapshot. Configure the base URL before
  triggering a new event; redelivering an older event does not rebuild its
  snapshot or add a missing link.

---

## Delivery snapshots, test sends, and redelivery

Delivery target state is immutable per delivery. URL, method, headers, secret,
retry settings, enabled state, payload profile, and payload format are copied
into the delivery when it is created.

- **Retries** keep the same delivery ID and target snapshot. Endpoint edits
  apply to deliveries created afterwards.
- **Redelivery** creates a new delivery with a new delivery ID, copies the
  source delivery's target snapshot, and links it through `redelivered_from`.
  The original delivery's status, attempts, and error remain unchanged. The
  event's stored snapshot is replayed rather than re-reading the live object;
  the normal source-event retention and pending-retry guards still apply. See
  [Delivery tracking, retries and redelivery](webhooks-and-automation.md#delivery-tracking-retries-and-redelivery).
- **Standard test sends** use `event: "test"` and
  `model: "extras.WebhookEndpoint"`. A `metadata` test keeps only the minimal
  test metadata; `summary` and `detailed` tests add a synthetic sample object
  and changes. They never read real tenant data.
- **Chat test sends** also use synthetic sample data for every profile. A
  `metadata` chat test uses the summary sample, while `summary` and `detailed`
  use the corresponding sample depth. The card footer carries the test
  delivery ID.
- Test sends use the endpoint's normal retry policy and appear in delivery
  history. A redelivered test send remains marked as a test send.

---

## Setting up Slack and Microsoft Teams

### Microsoft Teams Workflows (Power Automate)

1. In the target Teams channel, create a workflow using the **Post to a channel
   when a webhook request is received** trigger and copy the generated URL.
2. Create an ITAMbox **Webhook Endpoint** with that URL. Recognized Workflows
   hosts are detected in `auto` mode; select `teams` explicitly for a custom or
   regional host.
3. Choose the payload profile needed for standard JSON deliveries and link the
   endpoint to an enabled [Event Rule](webhooks-and-automation.md#event-rules).
   Chat event cards use the curated event snapshot.
4. Use **Send test webhook** and verify the Adaptive Card. If the workflow
   rejects it, confirm that the trigger accepts Adaptive Cards v1.4 and set
   `payload_format: teams` explicitly when host detection is uncertain.

### Slack Incoming Webhooks and relays

1. Create an **Incoming Webhook** for the target Slack channel and copy its URL.
2. Create a **Webhook Endpoint** with that URL. `hooks.slack.com` is detected
   automatically; select `slack` explicitly for Mattermost, Rocket.Chat, n8n,
   or another compatible relay.
3. Choose the payload profile needed for standard JSON deliveries and link the
   endpoint to an enabled Event Rule. Chat event cards use the curated event
   snapshot.
4. Use **Send test webhook** and verify the Block Kit message. Synthetic test
   samples do not contain real object links; configure `ITAMBOX_BASE_URL` and
   trigger a new event to verify a real deep-link button.

---

## Alert notifications through channels

Slack and Microsoft Teams [Notification Channels](alerts-and-notifications.md#channel-types)
use the same card builders. The channel type selects the adapter; channels do
not expose a separate `payload_format` setting.

Alert cards carry the alert subject and message, a `Severity` fact, and `Rule`,
`Tenant`, and `Alert type` facts. They include a deep-link button/action when
`ITAMBOX_BASE_URL` and the affected object's detail route provide a valid URL.
Alert channel delivery remains synchronous and single-attempt; it does not use
the webhook delivery retry or redelivery state machine. See
[Delivery semantics](alerts-and-notifications.md#delivery-semantics-single-attempt-policy).

---

## Troubleshooting

**A standard payload has no object data**

: Confirm that the endpoint uses `payload_profile: summary` or `detailed` and
  that the event was emitted while an eligible rule needed a snapshot. Models
  without a curated projector provide only minimal identity data, and the size
  cap can omit optional fields with `truncated: true`.

**A chat card has only identity facts**

: The event has no usable curated snapshot facts. Check that the event was
  emitted for an eligible rule and endpoint, and trigger a new event after
  correcting the endpoint or rule configuration.

**No link button or action appears**

: Configure a valid absolute `ITAMBOX_BASE_URL`, ensure the object has a
  routable detail view, and trigger a new event. Existing event snapshots keep
  their original `object_url` behavior.

**A custom relay receives the standard envelope**

: `auto` recognizes only the documented provider hosts. Set `payload_format`
  to `slack` or `teams` explicitly on the endpoint and trigger a new delivery.

**A test send does not contain real object data**

: This is intentional. Standard and chat test sends use synthetic samples so
  testing never discloses tenant data. Use a temporary Event Rule on a
  low-traffic model if you need to inspect a real event payload.

For delivery statuses, retries, and redelivery guards, see
[Webhooks & Automation troubleshooting](webhooks-and-automation.md#troubleshooting).

---

## Related documentation

- [Webhooks & Automation](webhooks-and-automation.md) — endpoint and rule
  configuration, the frozen envelope, delivery tracking, retries, HMAC
  verification, and redelivery guards
- [Event Rule Conditions](event-rule-conditions.md) — structured rule filters
  and legacy migration
- [Alerts & Notifications](alerts-and-notifications.md) — alert rules and
  notification channel delivery semantics
- [Compatibility policy for 1.x](../policies/compatibility.md) — wire
  versioning and envelope guarantees

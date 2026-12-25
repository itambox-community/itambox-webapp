# Event Rules

An **Event Rule** matches supported lifecycle events for a selected model and triggers a webhook or in-app notification. This is a model/API reference; see [Event Rule Conditions](../../usage/event-rule-conditions.md), [Webhook Payloads & Chat Adapters](../../usage/webhook-payloads-and-chat.md), and [Webhooks & Automation](../../usage/webhooks-and-automation.md) for the supported workflows and payload contracts.

## Attributes

| Field | Description | Type | Required |
| --- | --- | --- | --- |
| **Action Config** | Fallback webhook target settings (`url`, `method`, `headers`, `secret`) used only when no Webhook Endpoint is linked. It does not template or override the outbound payload. | JSON | No |
| **Action Type** | Type of action to trigger (e.g., Webhook). | Choice | Yes |
| **Conditions** | Optional structured version 1 conditions (match `all`/`any`, 1–10 predicates, allowlisted fields per model). Empty conditions and historical empty `rules` lists are unconditional. Authored legacy conditions without `"version": 1` are preserved, readable, and fail closed. | JSON | No |
| **Enabled** | Flag indicating if this rule is actively monitored. | Boolean | Yes |
| **Events** | List of event types triggering this rule (e.g., `create`, `update`, `delete`). | JSON | Yes |
| **Model** | The target database model being monitored. | Foreign Key | Yes |
| **Name** | Descriptive name for the event rule. | String | Yes |
| **Tenant** | Tenant context that owns this rule. Null implies a system-wide rule. | Foreign Key | No |
| **Webhook** | Target Webhook Endpoint to invoke when the rule conditions match. | Foreign Key | No |

## Features & Validation

* **Structured Conditions**: The Event Rule form and REST API validate the version 1 schema, allowed operators, per-model fields, value bounds, tenant boundaries, and transition-event compatibility. Evaluation uses allowlisted event facts captured at emission time; see [Event Rule Conditions](../../usage/event-rule-conditions.md).
* **Legacy Preservation**: Authored legacy conditions without `"version": 1` remain readable, report `conditions_withdrawn: true`, and fail closed until explicitly migrated to version 1 or cleared. Historical empty `rules` lists remain unconditional and report `false`.
* **Webhook Mapping**: A linked Webhook Endpoint takes precedence over `action_config` target settings. Its URL, method, headers, secret, retry policy, `payload_profile`, and `payload_format` are snapshotted for the delivery.

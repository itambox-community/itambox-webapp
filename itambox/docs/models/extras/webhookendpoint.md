# Webhooks

A **Webhook Endpoint** configures the system to send real-time HTTP POST requests or payloads to external web servers or automation endpoints when matching events occur inside ITAMbox.

## Attributes

| Field | Description | Type | Required |
| --- | --- | --- | --- |
| **Enabled** | Flag indicating if this webhook is active. | Boolean | Yes |
| **Headers** | Custom HTTP headers sent with the webhook call. | JSON | No |
| **HTTP Method** | The HTTP verb to use (e.g. `POST`, `PUT`, `PATCH`). | Choice | Yes |
| **Name** | Unique name identifying the webhook endpoint. | String | Yes |
| **Payload Format** | Wire format: `auto` (default), `standard`, `slack`, or `teams`. `auto` detects recognized Slack and Microsoft Teams hosts; explicit values support custom hosts and Slack-compatible relays. | Choice | Yes |
| **Payload Profile** | Curated object snapshot depth: `metadata` (default), `summary`, or `detailed`. `metadata` preserves the 1.x metadata payload. | Choice | Yes |
| **Retry Backoff** | Time in seconds to wait between retries. | Integer | Yes |
| **Retry Count** | Maximum retry attempts if the delivery fails. | Integer | Yes |
| **Secret** | Shared secret used to sign standard v1 payloads (HMAC-SHA256 signature is included in the headers). | String | No |
| **Tenant** | Tenant context that owns this webhook. Null implies a global/system-wide webhook. | Foreign Key | No |
| **URL** | The destination URL to send HTTP payloads to. | String | Yes |

## Features & Validation

* **Security Verification**: Uses the shared secret to generate a verifiable HMAC header payload signature for standard v1 payloads.
* **Automatic Retries**: Implements exponential or fixed backoff retries when destination servers respond with HTTP error statuses.
* **Curated Snapshots**: `summary` and `detailed` opt into allowlisted object fields and `object_url` inside `data`; secrets, credentials, encrypted values, and excluded fields are never included.
* **Chat Adapters**: `slack` sends Slack Block Kit and `teams` sends a Microsoft Teams Adaptive Card v1.4. See [Webhook Payloads & Chat Adapters](../../usage/webhook-payloads-and-chat.md) for envelope compatibility, setup, deep links via `ITAMBOX_BASE_URL`, test sends, and redelivery behavior.

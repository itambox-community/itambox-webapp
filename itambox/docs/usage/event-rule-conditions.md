# Event Rule Conditions

**Event Rule conditions** let an [Event Rule](webhooks-and-automation.md#event-rules)
decide which subscribed events actually trigger its action. Conditions are a
strict, versioned JSON document with a closed operator vocabulary and a
per-model field catalog. ITAMbox never evaluates arbitrary expressions,
templates, or regular expressions while matching a rule. An empty `conditions`
value (`{}` or `null`) remains unconditional and matches every subscribed event
for the model and scope. Historical empty forms such as `{"rules": []}` and
`{"type": "and", "rules": []}` also remain unconditional.

> [!IMPORTANT]
> Conditions filter **events**, not live records. ITAMbox records the
> allowlisted field values when it emits the event, and the rule evaluator reads
> only that event-owned data. A rule therefore returns the same result across
> worker retries, delayed processing, later edits, or deletion of the source
> record.

---

## Version 1 schema

Every non-empty condition document uses this flat schema:

```json
{
  "version": 1,
  "match": "all",
  "predicates": [
    {"field": "status", "op": "changed_to", "value": "retired"},
    {"field": "asset_type", "op": "in", "value": ["laptop", "desktop"]},
    {"field": "category", "op": "eq", "value": "workstations"}
  ]
}
```

| Member | Required | Rules |
|---|---|---|
| `version` | Yes | Must be the integer `1`. An authored conditions object without `"version": 1` is a legacy withdrawn rule (see [Legacy rules and migration](#legacy-rules-and-migration)); historical empty `rules` lists are the unconditional exception. |
| `match` | Yes | `all` requires every predicate to match; `any` requires at least one. |
| `predicates` | Yes | A flat list of 1 to 10 predicate objects. Predicates cannot be nested. |
| `predicates[].field` | Yes | A field allowed for the rule's model in the [field catalog](#supported-fields-by-model). |
| `predicates[].op` | Yes | One of the supported operators for the field type. |
| `predicates[].value` | Depends on the operator | A bounded scalar or a flat list of bounded scalars. |

Unknown members, nested predicate groups, unknown operators, fields outside the
model's catalog, and oversized values or lists are rejected when the rule is
saved. They also fail closed if they ever appear in stored data at evaluation
time: the rule is skipped and does not dispatch.

### Operators

| Operator | Kind | Behaviour |
|---|---|---|
| `eq` | Value | Matches when the field value equals the configured value. |
| `neq` | Value | Matches when the field value does not equal the configured value. |
| `in` | Value | Matches when the field value equals one of the values in a flat list. |
| `not_in` | Value | Matches when the field value equals none of the values in a flat list. |
| `exists` | Value | Takes a boolean value: `true` requires a present/non-empty field value; `false` requires an absent/empty value. |
| `contains` | Value | For text fields, a bounded case-insensitive substring match; for tag fields, a case-insensitive comparison against the complete slug, not a substring match. |
| `changed` | Transition | Takes a boolean value: `true` requires the previous and new values to differ; `false` requires them to be equal. |
| `changed_to` | Transition | Matches when the new value equals the configured value and the previous value was different. |
| `changed_from` | Transition | Matches when the previous value equals the configured value and the new value is different. |

Transition operators require a recorded previous and new value. A rule that
uses a transition operator must subscribe to a transition-capable event:
`update` for every model, or `checkin` for Asset Assignment rules
(`assets.assetassignment`), which is the only model that emits `checkin`.
Write validation rejects transition predicates for rules subscribed only to
`create`, `delete`, `restore`, `checkout`, or to `checkin` on any other model.
When an event has no transition record for the field, transition predicates do
not match.

### Value bounds

- A string value may contain at most 200 characters.
- Scalar values may be strings, integers, booleans, or `null`.
- `in` and `not_in` accept a flat list of at most 50 scalar values; nested lists
  and objects are rejected.
- Relation fields use the identifiers shown in the catalog: relation slugs or
  numeric IDs for `asset_type`, `category`, `location`, `manufacturer`,
  `supplier`, and `tenant`, and slug strings for status, type, and category
  fields. `contains` is the only case-insensitive string comparison; other value
  operators compare the recorded value exactly.
- Boolean fields such as `assigned_to_present`, `is_active`, and `auto_renew`
  use boolean values.

---

## Supported fields by model

The field catalog is an explicit allowlist per model. It never exposes secrets,
credentials, or personal data. A model that is not listed here can be filtered
only on `tenant` when it is tenant-anchored; every other field name is rejected
for that model.

| Model | Allowed predicate fields |
|---|---|
| `assets.asset` (Asset) | `status` (slug), `status_type` (slug), `asset_type` (slug/ID), `category` (slug/ID), `location` (slug/ID), `manufacturer` (slug/ID), `assigned_to_present` (bool), `tags` (slugs), `tenant` (slug/ID) |
| `assets.assetassignment` (Asset Assignment) | `is_active` (bool), `asset_status` (slug), `asset_type` (slug/ID), `tenant` (slug/ID) |
| `assets.assetrequest` (Asset Request) | `status` (slug), `priority` (slug), `asset_type` (slug/ID), `tenant` (slug/ID) |
| `assets.assetmaintenance` (Asset Maintenance) | `maintenance_type` (slug), `status` (slug), `tenant` (slug/ID) |
| `assets.warranty` (Warranty) | `warranty_type` (slug), `tenant` (slug/ID) |
| `procurement.purchaseorder` (Purchase Order) | `status` (slug), `supplier` (slug/ID), `tenant` (slug/ID) |
| `procurement.contract` (Contract) | `status` (slug), `contract_type` (slug), `auto_renew` (bool), `tenant` (slug/ID) |
| `licenses.license` (License) | `license_type` (slug), `tenant` (slug/ID) |
| `subscriptions.subscription` (Subscription) | `status` (slug), `billing_cycle` (slug), `tenant` (slug/ID) |
| `inventory.accessory` (Accessory), `inventory.consumable` (Consumable), `inventory.component` (Component) | `category` (slug/ID), `manufacturer` (slug/ID), `tenant` (slug/ID) |
| `compliance.custodyreceipt` (Custody Receipt) | `status` (slug), `tenant` (slug/ID) |
| Other event-capable models | `tenant` (slug/ID) only when the model is tenant-anchored; every other field is rejected |

### Tenant boundary

Tenant scoping applies to conditions as well as to rule dispatch:

- Matching uses the event object's **own** tenant, never the ambient user or
  request tenant.
- A tenant-scoped rule may use a `tenant` predicate only for its own tenant.
  Targeting another tenant is rejected when the rule is saved and fails closed
  at evaluation time, so a rule cannot act as a cross-tenant oracle.
- A system-wide rule (`tenant = null`) may use `tenant` predicates to filter
  events by tenant.

---

## Using conditions in the UI and REST API

Create or edit a rule under **Extras → Event Rules**. Enter the version 1
document in the **Conditions** field; leave the field blank or `{}` for an
unconditional rule. For a new rule, the form shows a version 1 example and a
link to this field catalog. It validates the schema before saving and shows
field-specific errors for invalid members, unsupported operators, fields
outside the model catalog, or oversized values. The detail view labels accepted
documents as **Structured version 1** and labels authored legacy documents as
**Withdrawn legacy conditions**.

The REST API exposes the same JSON in the `conditions` field on
`/api/extras/event-rules/`. Invalid conditions return HTTP 400 with validation
detail. Rules with legacy withdrawn conditions report `conditions_withdrawn:
true`; rules with accepted version 1 conditions or historical empty forms
report `false`. A valid update to `conditions` takes effect for events emitted
after the change; past events are not re-evaluated.

---

## Legacy rules and migration

Before structured conditions existed, rules could carry free-form JSON
conditions. Those legacy forms are withdrawn for 1.0 because the v1 event
envelope carries only event metadata and cannot evaluate them reliably.

An authored conditions object **without** `"version": 1` - for example
`{"rules": [...]}` with predicates or a bare
`{"field": "status", "op": "eq", "value": "deployed"}` - remains preserved and
readable, but:

- it is classified as withdrawn (`conditions_withdrawn` is `true`);
- the rule fails closed and never dispatches, regardless of its `enabled` flag;
- the UI displays it as preserved legacy content rather than an active filter;
- upgrading never rewrites or silently activates it.

Historical empty forms are the exception. A document whose only members are an
empty `rules` list and an optional `type` member, such as `{"rules": []}` or
`{"type": "and", "rules": []}`, remains unconditional, reports
`conditions_withdrawn: false`, and is not included in the withdrawn-rule
report.

### Migrating a legacy rule

1. List rules that still carry withdrawn conditions:

    ```bash
    python manage.py eventrule_withdrawn_report
    ```

2. For each rule, decide whether it needs filtering. If not, clear its
   conditions to make it unconditional.
3. Rewrite the legacy expression as a version 1 document using the
   [schema](#version-1-schema) and [field catalog](#supported-fields-by-model),
   then save the rule in the UI or REST API. Replacing legacy JSON with a valid
   version 1 document (or clearing it) is an explicit migration and is allowed.
4. Confirm `conditions_withdrawn` is `false` and verify the rule with a test
   event before relying on it in production.

> [!WARNING]
> Do not roll back to an application release that predates structured conditions
> while rules contain version 1 conditions unless you first clear or restore
> those conditions. Older releases do not recognize the version 1 members and
> can treat the document as unconditional instead of failing closed. Follow the
> [upgrade and rollback procedure](../operations/upgrades.md#rollback) and
> restore the matching pre-upgrade state instead.

---

## Troubleshooting

**My rule no longer fires after upgrading**

: Check whether it still contains legacy withdrawn conditions. Run
  `python manage.py eventrule_withdrawn_report` and migrate or clear the
  rule's conditions. Check that `enabled` is set, the event is included in
  `events`, the model matches, and the linked endpoint is enabled.

**My new condition document is rejected**

: Confirm `"version": 1` is present, `match` is `all` or `any`, `predicates`
  contains 1 to 10 flat predicate objects, and every `field` is listed for the
  rule's model in the [field catalog](#supported-fields-by-model). Check the
  [operator](#operators) and [value bounds](#value-bounds); strings over 200
  characters and lists over 50 values are rejected.

**A condition with `changed_to` or `changed_from` never matches**

: Transition predicates need a recorded previous and new value. Verify the rule
  listens for `update`, or `checkin` for Asset Assignment rules, and that the
  field is in the model's catalog. Events without a transition record for the
  field do not match transition predicates.

**A tenant rule cannot use a tenant filter for another tenant**

: This is intentional tenant isolation. A tenant-scoped rule may target only
  its own tenant; use a system-wide rule if you need to filter across tenants.

**My legacy rule is visible but does not fire**

: Authored legacy conditions are preserved fail-closed until you explicitly
  migrate them to version 1 or clear them. Historical empty `rules` lists are
  unconditional and do not need migration. Follow
  [Migrating a legacy rule](#migrating-a-legacy-rule).

---

## Related documentation

- [Webhooks & Automation](webhooks-and-automation.md) - event rules, event
  types, delivery, retries, and redelivery
- [Webhook Payloads & Chat Adapters](webhook-payloads-and-chat.md) - payload
  profiles, Slack/Teams formats, deep links, and test sends
- [Upgrade policy](../policies/upgrade.md) and [Upgrades](../operations/upgrades.md)

# Capability Maturity

ITAMbox declares maturity **per capability**, not per module. A capability is a
named slice of the product with a declared maturity, a declared way of being
switched on, and declared known limitations. This page explains what the grades
mean for a deployment; it is the public contract behind the maturity banners
and badges shown in the application UI.

## Grades

| Grade | Meaning for an operator | Upgrade/compatibility consequence |
|---|---|---|
| **Stable** | Part of the supported product contract. Always on; there is no switch to disable it. | Covered by the compatibility promise of the current release line. Breaking changes are handled through the normal upgrade path and changelog. |
| **Beta** | Functional and in active use, but the data model, API shape, configuration, or feature set may change between minor releases. May be enabled by default, opt-in through configuration, or opt-in through an application object — see the table below. | Check the capability's activation and limitations before depending on it. A future upgrade may require rebuilding saved objects (for example report templates) or adjusting configuration. |
| **Experimental** | Not covered by the 1.0 compatibility promise. Interfaces may change in any release. Always opt-in. | Pin both ITAMbox and the capability together (for example the plugin and its host revision) and test each combination in a non-production environment before deployment. |

Security-critical capabilities (for example authorization and tenant resource
grants) are always Stable-grade **and cannot be deactivated**: no configuration
can switch the authorization path off.

**Always on means always available.** A Stable grade promises that the
capability's surfaces cannot be switched off by configuration; it does not
promise that effects happen by themselves. A capability whose effect requires an
operator-created object — a webhook endpoint, an event rule, an alert rule, a
notification channel — remains completely dormant until that object exists and
is enabled. Webhooks and Event Rules are one example: the capability is Stable
and always available, and nothing is ever delivered until an administrator
deliberately creates and enables an endpoint and a rule. Alert Rules and
Channels behave the same way: nothing is notified until an administrator
deliberately creates an active rule with attached, enabled channels, and no
rule or channel is ever provisioned or enabled automatically. SCIM
Provisioning behaves the same way: the mounts are Stable and always
available, and nothing is ever provisioned until an administrator
deliberately mints a scope-bound, write-enabled token and an identity
provider calls the mounts.

## Activation modes

| Mode | How it is switched on | Example in this release |
|---|---|---|
| Enabled by default | Part of every deployment; no action needed. | Curated Reports, Report Designer, Alerts and Notifications, Alert Rules and Channels, Webhooks and Event Rules, Purchase Orders and Contracts, Asset Request Procurement Seam, SaaS Subscriptions, SCIM Provisioning, Role Grants, Tenant Resource Grants, Plugin System |
| Opt-in through configuration | An operator sets an environment variable / setting; takes effect on restart. | Asset Request auto-approval (`ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS`) |
| Opt-in through an application object | An administrator creates or enables a record in the application. | — (no capability in this release relies on it) |

A capability that is not switched on is reported as **inactive** — it keeps its
declared grade, but contributes none of its surfaces until it is activated.
Capabilities that are Stable cannot be switched off and are never reported
inactive.

## Capabilities in this release

| Capability | Grade | Activation | Operator documentation |
|---|---|---|---|
| Curated Reports | Stable | Enabled by default | [Reports & Exports](../usage/reports-and-exports.md) |
| Report Designer | Stable | Always on | [Reports & Exports](../usage/reports-and-exports.md) |
| Scheduled Reports | Stable | Always on; delivery requires a running worker and an active schedule row | [Reports & Exports](../usage/reports-and-exports.md) |
| Alerts and Notifications | Stable | Enabled by default | [Alerts & Notifications](../usage/alerts-and-notifications.md) |
| Alert Rules and Channels | Stable | Enabled by default; delivery requires an active rule and attached, enabled channels | [Alerts & Notifications](../usage/alerts-and-notifications.md) |
| Webhooks and Event Rules | Stable | Enabled by default; delivery requires an enabled event rule and endpoint | [Webhooks & Automation](../usage/webhooks-and-automation.md) |
| Role Grants | Stable | Enabled by default (security-critical) | [Tenant Role](../models/organization/tenantrole.md) |
| Tenant Resource Grants | Stable | Enabled by default (security-critical) | [Resource Grant Expiry](resource-grant-expiry.md) |
| Purchase Orders and Contracts | Stable | Enabled by default | [Contracts & Purchase Orders](../usage/contracts-and-purchase-orders.md) |
| Asset Request Procurement Seam | Stable | Always on | [Asset Requests](../usage/asset-requests-and-reservations.md) |
| SaaS Subscriptions | Stable | Enabled by default | [Subscription](../models/subscriptions/subscription.md) |
| SCIM Provisioning | Stable | Always on; provisioning requires an administrator-configured identity provider and a scoped, write-enabled token | [SCIM Provisioning](../integration/scim.md) |
| Plugin System | Stable | Always on; zero configured plugins by default (operators install and enable plugins via `ITAMBOX_PLUGINS`) | [Plugin guide](../plugins/getting_started.md) |

## Verifying the declared state

The `capabilities` management command reports every capability, its declared
grade and activation mode, its **current** state, and what kind of source
decides it — without printing any configured value:

```bash
python manage.py capabilities
python manage.py capabilities --format json
```

```text
CAPABILITY                          CLASS    MODE       STATE     SOURCE          VALUE
reporting.designer                  stable   always-on  active    always          present
automation.webhooks                 stable   always-on  active    always          present
alerting.rules                      stable   always-on  active    always          present
organization.resource_grants *      stable   always-on  active    always          present
users.scim_provisioning             stable   always-on  active    always          present
```

(* marks security-critical capabilities, which cannot be deactivated.)

A capability whose probe cannot run (for example because the database is
unreachable) reports `active: false` with `probe_error` set to the exception
*type* in JSON output, which the table renders as `error (<ExceptionType>)` —
never the exception message, so a failing probe cannot leak a credential into a
terminal or log shipper.

## What this page does not cover

Module-level or repository-internal maturity definitions, promotion processes,
test matrices, and gate identifiers are maintainer material and are not part
of the public operator contract.

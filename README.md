<p align="center">
  <a href="https://itambox.dev">
    <img src="assets/readme/header.svg" alt="ITAMbox - open-source IT asset management" width="100%">
  </a>
</p>

<p align="center">
  <strong>Open-source, self-hosted IT asset management for internal IT teams and MSPs.</strong><br>
  Track hardware, stock, software, licenses, subscriptions, procurement, custody, and audits in one multi-tenant system.
</p>

<p align="center">
  <a href="https://itambox.dev">Website</a>
  · <a href="https://demo.itambox.dev">Live demo</a>
  · <a href="itambox/docs/index.md">Docs</a>
  · <a href="CHANGELOG.md">Changelog</a>
  · <a href="CONTRIBUTING.md">Contributing</a>
  · <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-6f42c1.svg" alt="Apache-2.0 license"></a>
  <a href="https://github.com/itambox-community/itambox-webapp/actions/workflows/ci.yml"><img src="https://github.com/itambox-community/itambox-webapp/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <img src="https://img.shields.io/badge/status-stable-2ea44f.svg" alt="Stable release">
  <img src="https://img.shields.io/badge/python-3.12-3776ab.svg" alt="Python 3.12">
  <img src="https://img.shields.io/badge/database-PostgreSQL%2016%2B-4169e1.svg" alt="PostgreSQL 16 or newer">
</p>

<p align="center">
  <img src="assets/readme/hero-tour.webp" width="900" alt="Product tour: asset search, check-out basket, license seats and tenant switching">
</p>

## What ITAMbox is

ITAMbox is a self-hosted IT asset management platform built for teams that outgrew spreadsheets and disconnected tools. It tracks the full lifecycle of an asset, from request and purchase order to stock, assignment, maintenance, audit, and retirement, while keeping hardware, software, commercial data, and accountability linked together.

ITAMbox is not an RMM, MDM, ticketing system, or ERP. It works alongside those tools as the source of truth for what you own, who has it, what it costs, and how it is licensed.

<p align="center">
  <img src="assets/readme/asset.webp" width="900" alt="Asset record showing hardware details, custody, warranty and lifecycle costs">
</p>

## Key features

- **Full hardware & stock lifecycle:** Assets, accessories, consumables, components, kits, check-in/check-out baskets, reservations, loaners, maintenance, and disposal workflows.
- **Software, licenses & SaaS:** Software catalog, installed software tracking, seat-based licenses, SaaS subscriptions, renewals, and utilization tracking.
- **Procurement & financials:** Requests, approvals, fulfillment, purchase orders, suppliers, contracts, warranties, cost centers, and depreciation.
- **Multi-tenancy built for MSPs:** Strict tenant isolation enforced in the authorization layer, tenant groups, delegated administration, and time-bound cross-tenant resource grants.
- **Compliance & auditability:** Custody receipts and e-sign handoffs, barcode/QR audit campaigns, full change history, retention controls, and soft-delete recovery.
- **Customizable data model:** Custom fields, fieldsets, tags, label printing, saved filters, dashboards, configurable tables, and a built-in Report Designer (HTML, CSV, PDF, XLSX).
- **APIs, identity & automation:** Tenant-scoped REST/OpenAPI and read-only GraphQL APIs, LDAP/SAML/OIDC/TOTP, SCIM provisioning, Intune discovery, bulk CSV import/export, webhooks, event rules, alerts, scheduled reports, and a Stable plugin API.

## Try the live demo

Explore ITAMbox at **[demo.itambox.dev](https://demo.itambox.dev)** (redeployed automatically from `main` with sample data; resets periodically, so do not enter real data):

| Username | Password | Role |
|---|---|---|
| `lars.eklund` | `demopass2026` | MSP staff at Northwind IT |
| `admin@helixbio.com` | `demopass2026` | Tenant admin at HelixBio |
| `niklas.jung@helixbio.com` | `demopass2026` | Regular employee at HelixBio |

## Quick start & deployment

Official container images are published on every tagged release to GitHub Container Registry:

```bash
docker pull ghcr.io/itambox-community/itambox-webapp:1.2.1
```

Images include build-provenance and SPDX SBOM attestations. You can also run ITAMbox from source or a local build.

- **Evaluate locally (non-production):** `docker compose -f docker-compose.eval.yml up` starts a disposable stack with generated secrets, migrations, and a printed login for `http://localhost:8000`; no `.env` file is required.
- **Install & deploy:** [Installation guide](itambox/docs/operations/installation.md)
- **Backups & upgrades:** [Backup and restore](itambox/docs/operations/backup-restore.md) · [Upgrade guide](itambox/docs/operations/upgrades.md)
- **Integrations:** [REST & GraphQL](itambox/docs/integration/developer_guide.md) · [SCIM](itambox/docs/integration/scim.md) · [Bulk import](itambox/docs/integration/bulk_import_guide.md)
- **Development:** [CONTRIBUTING.md](CONTRIBUTING.md) · [DEVELOPMENT.md](DEVELOPMENT.md) · [Plugin guide](itambox/docs/plugins/getting_started.md)

## Screenshots

<p align="center">
  <strong>Multi-tenant workspace</strong><br>
  <img src="assets/readme/tenant-tabs.webp" width="900" alt="ITAMbox tenant-aware workspace for an MSP operating across authorized customer environments">
</p>

<p align="center">
  <strong>Procurement & purchase orders</strong><br>
  <img src="assets/readme/procurement.webp" width="900" alt="Purchase order showing supplier, delivery location, line items and order value">
</p>

<p align="center">
  <strong>Audit campaigns</strong><br>
  <img src="assets/readme/audit.webp" width="900" alt="ITAMbox audit campaign with expected assets and scan results">
</p>

<p align="center">
  <strong>Mobile dashboard</strong><br>
  <img src="assets/readme/dashboard-mobile.webp" width="390" alt="ITAMbox mobile dashboard with operations overview, stock alerts, and subscription renewals">
</p>

## Tech stack

- **Backend:** Django 5.2, Python 3.12, PostgreSQL 16+
- **Frontend:** Server-rendered Tabler UI with HTMX, TypeScript, and SCSS
- **APIs:** Django REST Framework + drf-spectacular (OpenAPI) and Strawberry GraphQL (read-only)
- **Async & caching:** django-q2 (PostgreSQL ORM broker) and Valkey/Redis

## Releases & maturity

The current release is `1.2.1` (stable `1.2.x` line). Upgrade paths and version compatibility are defined in the [upgrade policy](itambox/docs/policies/upgrade.md) and [compatibility policy](itambox/docs/policies/compatibility.md). Feature status and known limitations are tracked per capability in the [capability maturity guide](itambox/docs/operations/capability-maturity.md).

## Community & security

- Questions, ideas, and feedback: [GitHub Discussions](https://github.com/itambox-community/itambox-webapp/discussions)
- Bug reports: [Issue tracker](https://github.com/itambox-community/itambox-webapp/issues/new?template=bug_report.md)
- Security vulnerabilities: Do not open a public issue. Follow [SECURITY.md](SECURITY.md) or email [security@itambox.dev](mailto:security@itambox.dev).

## License

Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for third-party attributions.

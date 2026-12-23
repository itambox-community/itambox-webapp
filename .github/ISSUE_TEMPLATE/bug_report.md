---
name: Bug Report
about: Create a report to help us improve ITAMbox
title: '[Bug]: '
labels: bug
assignees: ''

---

<!--
Security vulnerabilities must be reported privately through SECURITY.md
(GitHub Private Vulnerability Reporting or security@itambox.dev with the
subject prefix [ITAMbox Security]); do not open a public issue for them.
Never include secrets, tokens, credentials, customer or tenant data, database
dumps, backups, .env or other environment files, or encryption keys in this
issue or its attachments. Redact logs and configuration, and use synthetic data.
-->

### Environment

- ITAMbox version: <!-- exact version from /api/status/, the login page, or the footer; e.g. 1.3.0 or 1.0.0-alpha.1 -->
- Exact artifact: <!-- container image digest (`docker compose images`) or, for a source build, the full Git commit SHA (`git rev-parse HEAD`); the version string alone does not identify the running build -->
- Installation method: <!-- official container image, bundled Docker Compose stack, or source checkout -->
- PostgreSQL: <!-- major version (16 or 18) and whether the bundled database service or an external PostgreSQL instance is used -->
- Capability and maturity grade: <!-- affected capability and its grade (Stable, Beta, or Experimental) from the UI badge or `python manage.py capabilities`; note whether the capability is inactive or reports an `error` state -->
- Worker state: <!-- whether the django-q2 worker (`qcluster`) is running, e.g. the `worker` service in `docker compose ps`; include this when the issue involves scheduled work, alerts, reports, webhooks, or other background jobs -->
- Relevant configuration: <!-- caching, reverse proxy, rate limiting, SSO, email, or other settings related to the issue; omit secret values -->
- Browser and operating system: <!-- for UI issues, e.g. Firefox on Linux -->
- Python and Django versions: <!-- optional; include for source-built deployments when relevant -->

### Upgrade or restore context

<!-- Complete this section when the issue appeared during an upgrade or restore; otherwise write "Not applicable". -->

- Upgrading or restoring from: <!-- previous version or revision -->
- Declared upgrade origin: <!-- confirm the source matches the target release's supported upgrade origin, as defined in itambox/docs/policies/upgrade.md -->
- Migration preflight output: <!-- output of `python manage.py migration_baseline_preflight --format=json` -->
- First migration error: <!-- first error reported by the migration run, with secrets removed -->

### Steps to Reproduce

1. Go to '...'
2. Click on '...'
3. Scroll down to '...'
4. See error

### Expected Behavior
<!-- A clear and concise description of what you expected to happen. -->

### Actual Behavior
<!-- A clear and concise description of what actually happened. Include sanitized error tracebacks if applicable. -->

### Screenshots / Logs
<!-- Add screenshots or relevant `app`/`worker` log output here if applicable. Remove secrets, tokens, credentials, tenant or customer data, and personal information first. Do not attach database dumps, backups, .env files, or keys. -->

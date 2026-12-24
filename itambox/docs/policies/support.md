# Support policy for 1.x

This page states which releases receive fixes, how to report a defect, what to
expect back, and what the project does not provide. ITAMbox is open-source,
self-hosted software. This policy describes commitments the project keeps and
says plainly what it does not.

It is not a service-level agreement. No response time, resolution time, or
availability is promised. Vulnerability reporting has its own channel and rules
in the [security policy](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md), which this page does not
replace.

## What "supported" means

A supported release is one for which a defect report is accepted as a regression
against documented behavior and a fix is considered. Supported does not mean a
fix is scheduled, dated, or guaranteed.

## Which versions receive fixes

- **The current stable minor line receives fixes.** A fix ships as a patch
  release of that line.
- **A previous minor line may receive a time-boxed window for critical fixes.**
  The window is announced when it opens and does not cover regular defects. No
  such window is announced for this release. This window covers non-security
  critical defects; security support is governed separately by the
  [security policy](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md)
  and targets only the latest published release.
- **Fixes on a maintained line ship as patch releases**; the changelog records
  what each patch contains.
- **Security support is governed separately by the [security policy](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md).**
  The latest published release is the supported target for security reports;
  superseded releases and prereleases do not receive dedicated security fixes.
- `main` is the development state, not a release, and is not supported for
  production use. Reports against it are welcome as feedback.
- Prereleases (`alpha`, `beta`, `rc`) are superseded by `v1.0.0` and receive no
  fixes once it is published.

## Support by capability grade

The grade of a capability, as described in the
[compatibility policy](compatibility.md) and listed in
[Capability maturity](../operations/capability-maturity.md), decides how a defect
report is treated:

| Grade | Defect reports |
|---|---|
| **Stable** | Accepted as regressions against the documented contract. |
| **Beta** | Accepted. The data model, API shape, or feature set may change between minor releases, so a fix may arrive as a change of shape. |
| **Experimental** | Security fixes only. Functional defects are accepted as feedback, not as regressions. |

No grade waives tenant isolation, authorization, preservation of recorded data,
or secret handling. A defect that lowers one of them is handled as a security
matter whatever the grade.

## Reporting a defect

- **Security vulnerabilities** go through the private channels in the
  [security policy](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md). Do not open a public issue.
- **Other defects** are reported as a [GitHub issue](https://github.com/itambox-community/itambox-webapp/issues/new/choose) using
  the bug report issue form.
- **Questions and usage help** belong in [GitHub Discussions](https://github.com/itambox-community/itambox-webapp/discussions).
- **Feature requests** use the feature request issue form. A request is not a
  commitment.
- **Documentation changes** use the documentation change issue form;
  **performance reports** use the performance report issue form.

## What to provide

Complete the required fields of the relevant issue form. Conditional and
optional fields apply only when relevant; write "Not applicable" where a
conditional field does not apply. A report that omits required information
cannot be assessed and may be closed until it is supplied.

### Bug reports

Required for the bug report form:

1. **The exact version**, from `/api/status/`, the login page, or the footer.
2. **The exact artifact**: for a pulled official image, the full
   `name@sha256:...` reference and digest (inspect it with
   `docker buildx imagetools inspect <image:tag>`); for a local build, the local
   image ID, the full source commit, and "locally built"; for a source
   deployment, the full Git commit SHA from `git rev-parse HEAD`. The version
   string alone does not identify what runs.
3. **The installation method**, the **PostgreSQL major version** (16 or 18),
   and whether the bundled database service or an external instance is used.
4. **Reproduction steps** from a known state, the **expected behavior**, and the
   **observed behavior**.

Conditional or optional for bug reports, when relevant:

- **UI defects**: browser and version, operating system, and relevant display
  or accessibility settings.
- **API defects**: endpoint, authentication type without the token, raw HTTP
  request and response with secrets removed, and relevant response headers.
- **Background-job defects**: task or schedule, queue state, and sanitized
  worker status.
- **Capability-specific defects**: capability key, maturity grade, activation
  mode, and the `active` state and `probe_error` values from
  `python manage.py capabilities --format json`.
- **Logs and configuration**: sanitized `app` and `worker` logs around the
  failure and relevant settings such as caching, proxy, and SSO, without secret
  values.
- **Upgrade failures**: source and target revisions, the output of
  `manage.py migration_baseline_preflight --format=json`, and the first error
  the migration reported.
- **Restore failures**: source and target revisions, dump format, whether the
  database and media snapshots came from the same backup set, the first restore
  error, `python manage.py showmigrations --plan` output, and whether an
  encrypted field and an API token created before the backup still verify.

### Other issue forms

- **Feature requests** require the practical problem and use case, the current
  workflow or workaround, and the proposed behavior; alternatives considered and
  implementation ideas are optional.
- **Documentation changes** require the page and section or anchor, the type of
  change, the current text or behavior, and the proposed correction or addition;
  the affected audience or workflow and the documentation version are optional.
- **Performance reports** require the operation or endpoint, the exact version,
  the exact artifact and installation, the dataset and environment, the
  reproduction and measurement method, the observed measurements, and the
  expected or comparison measurement; conditional diagnostics and hypotheses are
  optional.

Use synthetic or redacted data. Never attach a database dump, a backup, an `.env`
file, an encryption key, or a token to an issue.

## What response to expect

Maintenance is best-effort. Reports are read as capacity allows and answered when
there is something to say.

- A report that meets the requirements above is triaged and labelled. A
  reproducible regression in a Stable surface is prioritized over other work.
- There is no acknowledgement deadline, no resolution deadline, and no escalation
  path with a time attached.
- A report can be declined: out of scope, not reproducible, or against an
  unsupported release. The reason is given.
- Silence on a report means it has not yet been reached, not that it was
  rejected.

## What is community-only

The project does not provide the following. Community members may help each other
in Discussions, without commitment:

- operating, sizing, and tuning your deployment, including reverse proxy, TLS,
  worker, cache, and database topology;
- identity provider setup beyond the documented configuration keys;
- backup tooling, storage, and scheduling, and disaster recovery of the host;
- custom integrations, scripts, and third-party plugins;
- importing or cleaning your own data;
- releases other than the current stable line (except non-security critical
  defects covered by an explicitly announced previous-line critical-fix
  window), forks, and modified builds;
- any deployment not following the documented production configuration.

## What this policy does not promise

- No response or fix time, no on-call coverage, no weekend or holiday availability.
- No fix for a version outside the current stable line, except non-security
  critical defects covered by an explicitly announced previous-line
  critical-fix window.
- No dedicated security fix for a superseded release; the latest published
  release is the security-supported target and security support follows the
  security policy.
- No assistance recovering a deployment that has no verified backup.
- No support for Experimental surfaces beyond security fixes.

## Related

- [Support FAQ](../operations/support-faq.md)
- [Security policy](https://github.com/itambox-community/itambox-webapp/blob/main/SECURITY.md)
- [Compatibility policy](compatibility.md)
- [Upgrade policy](upgrade.md)

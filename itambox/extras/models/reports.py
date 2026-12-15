from croniter import croniter
from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.managers import (
    ExplicitScopeAllObjectsManager,
    ExplicitScopeManager,
    ExplicitScopeSoftDeleteManager,
)
from core.mixins import SoftDeleteMixin
from core.models import BaseModel, ChangeLoggingMixin
from core.report_keys import unknown_column_keys


class ReportTemplate(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    allow_global_tenant = True

    REPORT_TYPE_ASSET_SUMMARY = "asset_summary"
    REPORT_TYPE_LICENSE_UTILIZATION = "license_utilization"
    REPORT_TYPE_SUBSCRIPTION_RENEWALS = "subscription_renewals"
    REPORT_TYPE_ASSET_MAINTENANCE = "asset_maintenance"
    REPORT_TYPE_ASSET_DEPRECIATION = "asset_depreciation"
    REPORT_TYPE_SOFTWARE_INVENTORY = "software_inventory"

    REPORT_TYPE_CONTRACT_RENEWALS = "contract_renewals"
    REPORT_TYPE_WARRANTY_EXPIRATION = "warranty_expiration"
    REPORT_TYPE_ASSET_DISPOSAL_EOL = "asset_disposal_eol"
    REPORT_TYPE_HARDWARE_INVENTORY = "hardware_inventory"
    REPORT_TYPE_CUSTODY_COMPLIANCE = "custody_compliance"

    REPORT_TYPE_CHOICES = [
        (REPORT_TYPE_ASSET_SUMMARY, _("Asset Inventory Summary")),
        (REPORT_TYPE_LICENSE_UTILIZATION, _("License Utilization")),
        (REPORT_TYPE_SUBSCRIPTION_RENEWALS, _("Subscription Renewals")),
        (REPORT_TYPE_ASSET_MAINTENANCE, _("Asset Maintenance & Repairs")),
        (REPORT_TYPE_ASSET_DEPRECIATION, _("Asset Depreciation Summary")),
        (REPORT_TYPE_SOFTWARE_INVENTORY, _("Software Catalog & Installations")),
        (REPORT_TYPE_CONTRACT_RENEWALS, _("Contract Renewals & Expirations")),
        (REPORT_TYPE_WARRANTY_EXPIRATION, _("Warranty Expiration")),
        (REPORT_TYPE_ASSET_DISPOSAL_EOL, _("Asset Disposal & End-of-Life")),
        (REPORT_TYPE_HARDWARE_INVENTORY, _("Hardware Inventory (Accessories, Consumables, Components)")),
        (REPORT_TYPE_CUSTODY_COMPLIANCE, _("Custody & EULA Sign-off Compliance")),
    ]

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="report_templates",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this report template. Null represents system-wide templates."),
    )
    filter_tenants = models.ManyToManyField(
        "organization.Tenant",
        blank=True,
        related_name="filtered_templates",
        verbose_name=_("Filter Tenants"),
        help_text=_(
            "Filter compiled data to only include these selected tenants. If none are selected, aggregates data globally."
        ),
    )
    report_type = models.CharField(max_length=50, choices=REPORT_TYPE_CHOICES, verbose_name=_("Report Type"))
    included_columns = models.JSONField(
        default=list,
        blank=True,
        verbose_name=_("Included Columns"),
        help_text=_("Checked columns to render in the report data grid."),
    )
    include_summary_cards = models.BooleanField(
        default=True,
        verbose_name=_("Include Summary Cards"),
        help_text=_("Toggle displaying top card widgets (totals, counts, financial sums)."),
    )
    include_distribution_chart = models.BooleanField(
        default=False,
        verbose_name=_("Include Distribution Chart"),
        help_text=_("Toggle embedding spend or status distribution charts in the HTML report."),
    )
    group_by_field = models.CharField(
        max_length=100,
        blank=True,
        verbose_name=_("Group By Field"),
        help_text=_("Optional column key to group grid records under (e.g. location, status)."),
    )
    style_preset = models.CharField(
        max_length=50,
        default="default",
        verbose_name=_("Style Preset"),
        choices=[
            ("default", _("Executive (Branded)")),
            ("compact", _("Compact (Dense)")),
            ("financial", _("Financial (Ledger)")),
            ("minimal", _("Minimal (Clean)")),
        ],
    )
    template_content = models.TextField(
        blank=True,
        verbose_name=_("Custom HTML Template"),
        help_text=_("Optional sandboxed Jinja2 custom HTML template."),
    )

    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Report Template")
        verbose_name_plural = _("Report Templates")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_reporttemplate_name_active"
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_report_type_display()})"

    def get_absolute_url(self):
        return reverse("extras:reporttemplate_detail", kwargs={"pk": self.pk})

    def persisted_filter_tenant_ids(self):
        """Return the explicit persisted filter-scope ids without tenant scoping.

        Real model relations are read through their unscoped through-table
        manager so an ambient tenant cannot silently truncate the persisted
        constellation; lightweight test doubles use the relation's ``all()``
        fallback. Mirrors ``ScheduledReport.persisted_scope_tenant_ids``.
        """
        through = getattr(self.filter_tenants, "through", None)
        if through is not None:
            return sorted(
                set(
                    through._base_manager.filter(reporttemplate_id=getattr(self, "pk", None)).values_list(
                        "tenant_id", flat=True
                    )
                )
            )
        return sorted({tenant.pk for tenant in self.filter_tenants.all()})

    def clean(self):
        super().clean()
        unknown = unknown_column_keys(self.included_columns)
        if unknown:
            raise ValidationError(
                {"included_columns": _("Unknown report columns: %(keys)s") % {"keys": ", ".join(unknown)}}
            )


class ScheduledReport(ChangeLoggingMixin, BaseModel):
    objects = ExplicitScopeManager()
    allow_global_tenant = True

    FORMAT_HTML = "html"
    FORMAT_CSV = "csv"
    FORMAT_PDF = "pdf"
    FORMAT_XLSX = "xlsx"
    FORMAT_CHOICES = [
        (FORMAT_HTML, _("HTML Email")),
        (FORMAT_CSV, _("CSV Attachment")),
        (FORMAT_PDF, _("PDF Attachment")),
        (FORMAT_XLSX, _("Excel (XLSX) Attachment")),
    ]

    FREQUENCY_ONCE = "once"
    FREQUENCY_HOURLY = "hourly"
    FREQUENCY_DAILY = "daily"
    FREQUENCY_WEEKLY = "weekly"
    FREQUENCY_BIWEEKLY = "biweekly"
    FREQUENCY_MONTHLY = "monthly"
    FREQUENCY_QUARTERLY = "quarterly"
    FREQUENCY_YEARLY = "yearly"
    FREQUENCY_CRON = "cron"

    FREQUENCY_CHOICES = [
        (FREQUENCY_ONCE, _("Once")),
        (FREQUENCY_HOURLY, _("Hourly")),
        (FREQUENCY_DAILY, _("Daily")),
        (FREQUENCY_WEEKLY, _("Weekly")),
        (FREQUENCY_BIWEEKLY, _("Biweekly")),
        (FREQUENCY_MONTHLY, _("Monthly")),
        (FREQUENCY_QUARTERLY, _("Quarterly")),
        (FREQUENCY_YEARLY, _("Yearly")),
        (FREQUENCY_CRON, _("Custom Cron Expression")),
    ]

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="scheduled_reports",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this scheduled report. Null represents system-wide schedules."),
    )
    filter_tenants = models.ManyToManyField(
        "organization.Tenant",
        blank=True,
        related_name="filtered_schedules",
        verbose_name=_("Filter Tenants"),
        help_text=_(
            "Filter compiled data to only include these selected tenants. If none are selected, aggregates data globally."
        ),
    )
    report = models.ForeignKey(
        ReportTemplate, on_delete=models.CASCADE, related_name="schedules", verbose_name=_("Report")
    )
    schedule = models.ForeignKey(
        "django_q.Schedule",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scheduled_reports",
        verbose_name=_("Schedule"),
        help_text=_("Linked Django-Q Schedule"),
    )
    recipients = models.TextField(
        blank=True, default="", verbose_name=_("Recipients"), help_text=_("Comma-separated email addresses")
    )
    frequency = models.CharField(
        max_length=50, default="weekly", choices=FREQUENCY_CHOICES, verbose_name=_("Frequency")
    )
    format = models.CharField(max_length=20, choices=FORMAT_CHOICES, default=FORMAT_HTML, verbose_name=_("Format"))
    cron_expression = models.CharField(
        max_length=100,
        blank=True,
        verbose_name=_("Cron Expression"),
        help_text=_("Custom Cron Expression (e.g. '0 8 * * 1-5')"),
    )
    start_time = models.TimeField(
        null=True,
        blank=True,
        verbose_name=_("Start Time"),
        help_text=_("Time of day to run the schedule (e.g. 08:00:00)"),
    )
    channels = models.ManyToManyField(
        "extras.NotificationChannel", blank=True, related_name="scheduled_reports", verbose_name=_("Channels")
    )
    save_to_archive = models.BooleanField(
        default=True,
        verbose_name=_("Save To Archive"),
        help_text=_("Store a copy of generated reports in the local file archive"),
    )
    is_active = models.BooleanField(default=True, verbose_name=_("Is Active"))
    last_run = models.DateTimeField(null=True, blank=True, verbose_name=_("Last Run"))
    last_status = models.CharField(max_length=50, blank=True, verbose_name=_("Last Status"))
    last_accepted_fire_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=_("Last Accepted Fire"),
        help_text=_(
            "Newest intended run time accepted for execution. Informational marker only; per-occurrence "
            "idempotency is enforced by the fire records, where a redelivered occurrence is an exact-match no-op."
        ),
    )
    last_run_archive = models.ForeignKey(
        "ReportGenerationArchive",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        verbose_name=_("Last Run Archive"),
        help_text=_(
            "Output archive retained by the newest completed run. Retry delivery re-sends exactly this "
            "archive; a run that retained none clears the reference, so an older archived report is never "
            "redelivered in its place."
        ),
    )

    class Meta:
        ordering = ["name"]
        verbose_name = _("Scheduled Report")
        verbose_name_plural = _("Scheduled Reports")

    def __str__(self):
        return f"{self.name} -> {self.report.name}"

    @property
    def delivery_retryable(self):
        """Whether the last run left a retryable delivery failure to recover.

        Requires an active schedule: pausing a schedule stops its delivery, so
        the recovery action only surfaces while the schedule is enabled; a
        paused schedule must never dispatch externally, mirroring the run path
        that skips inactive schedules. Generation failures are terminal for
        the run and are recovered with ``Run now``; this only marks runs whose
        generation succeeded but whose delivery fan-out did not fully succeed,
        including legacy rows that still carry the pre-promotion
        ``delivery_`` status text. The action binds to the archive of the
        last run (``last_run_archive``): when that run retained no archive,
        retrying is refused so an older archived report can never be
        re-sent in its place.
        """
        if not self.is_active:
            return False
        if self.last_run_archive_id is None:
            return False
        return self.last_status in ("partial", "failed") or self.last_status.startswith("delivery_")

    def persisted_scope_tenant_ids(self):
        """Return explicit persisted filter-scope ids without tenant scoping.

        A schedule's own filter tenants take precedence over the report
        template's inherited filter tenants. Real model relations are read
        through their unscoped through-table manager so an ambient tenant
        cannot truncate the persisted scope; lightweight test doubles use
        their relation's ``all()`` fallback.
        """

        def relation_tenant_ids(relation, owner_field, owner_id):
            through = getattr(relation, "through", None)
            if through is not None:
                return set(through._base_manager.filter(**{owner_field: owner_id}).values_list("tenant_id", flat=True))
            return {tenant.pk for tenant in relation.all()}

        filter_ids = relation_tenant_ids(self.filter_tenants, "scheduledreport_id", getattr(self, "pk", None))
        report_id = getattr(self, "report_id", None)
        report = getattr(self, "report", None)
        if not filter_ids and report_id and report is not None:
            filter_ids = relation_tenant_ids(report.filter_tenants, "reporttemplate_id", report_id)
        return sorted(filter_ids)

    def explicit_scope_tenant_ids(self):
        """Backward-compatible alias for the persisted explicit scope helper."""
        return self.persisted_scope_tenant_ids()

    def effective_scope_tenant_ids(self):
        """Return the persisted tenant ids this schedule will compile.

        The owner tenant is only a fallback when neither the schedule nor its
        report template has an explicit persisted filter scope.
        """
        scope_ids = (
            self.persisted_scope_tenant_ids()
            if hasattr(self, "persisted_scope_tenant_ids")
            else ScheduledReport.persisted_scope_tenant_ids(self)
        )
        if scope_ids:
            return scope_ids
        report = getattr(self, "report", None)
        active_tenant = getattr(self, "tenant", None) or (getattr(report, "tenant", None) if report else None)
        return [active_tenant.pk] if active_tenant else []

    def scope_requires_authorization(self):
        """Whether this schedule cannot be represented by one owner tenant."""
        active_tenant = self.tenant or (self.report.tenant if self.report_id else None)
        scope_ids = self.effective_scope_tenant_ids()
        return active_tenant is None or scope_ids != [active_tenant.pk]

    def clean(self):
        super().clean()
        if self.frequency == "cron":
            if not self.cron_expression:
                raise ValidationError(
                    {"cron_expression": _("Cron expression is required when frequency is set to Custom Cron.")}
                )
            try:
                croniter(self.cron_expression, timezone.now())
            except (TypeError, ValueError):
                # croniter reports a malformed expression as CroniterError (a ValueError)
                # or CroniterBadTypeRangeError (a TypeError); its text is library-internal.
                raise ValidationError(
                    {
                        "cron_expression": _(
                            "Invalid Cron expression. Use five space-separated fields, e.g. 0 8 * * 1-5."
                        )
                    }
                ) from None
        if self.recipients:
            emails = [e.strip() for e in self.recipients.split(",") if e.strip()]
            if not emails:
                raise ValidationError({"recipients": _("No recipient email addresses entered.")})
            for email in emails:
                try:
                    validate_email(email)
                except ValidationError:
                    raise ValidationError(
                        {"recipients": _("'%(email)s' is not a valid email address.") % {"email": email}}
                    ) from None


class ScheduledReportFire(models.Model):
    """One accepted occurrence of a scheduled report.

    Idempotency is per ``(schedule, intended fire time)``: the unique record
    makes the insert the fence, so a broker redelivery of the same occurrence
    is an exact-match no-op, and out-of-order execution (parallel workers, a
    catch-up backlog replayed after downtime) can never let a newer occurrence
    discard an older, not-yet-accepted one.
    """

    schedule = models.ForeignKey(
        ScheduledReport,
        on_delete=models.CASCADE,
        related_name="fires",
        verbose_name=_("Scheduled Report"),
    )
    intended_fire_at = models.DateTimeField(verbose_name=_("Intended Fire"))
    accepted_at = models.DateTimeField(auto_now_add=True, verbose_name=_("Accepted At"))

    class Meta:
        ordering = ["-intended_fire_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["schedule", "intended_fire_at"],
                name="extras_scheduledreportfire_unique_occurrence",
            )
        ]
        verbose_name = _("Scheduled Report Fire")
        verbose_name_plural = _("Scheduled Report Fires")

    def __str__(self):
        return f"{self.schedule_id}@{self.intended_fire_at:%Y-%m-%d %H:%M:%S}"


class ScheduledReportScopeAuthorization(models.Model):
    """Durable approval for a scheduled report's cross-tenant scope."""

    scheduled_report = models.OneToOneField(
        ScheduledReport,
        on_delete=models.CASCADE,
        related_name="scope_authorization",
        verbose_name=_("Scheduled Report"),
    )
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="scheduled_report_scope_authorizations",
        editable=False,
        verbose_name=_("Authorized By"),
    )
    scope_tenant_ids = models.JSONField(default=list, editable=False, verbose_name=_("Authorized Tenant Scope"))
    approved_at = models.DateTimeField(default=timezone.now, editable=False, verbose_name=_("Approved At"))
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="revoked_scheduled_report_scope_authorizations",
        null=True,
        blank=True,
        editable=False,
        verbose_name=_("Revoked By"),
    )
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name=_("Revoked At"))

    @classmethod
    def approve(cls, scheduled_report, actor):
        """Persist an exact scope approval for a principal with cross-tenant permission."""
        if not getattr(actor, "is_active", False) or not actor.has_perm("reports.view_cross_tenant_reports"):
            raise PermissionDenied(_("Cross-tenant report scope approval requires the cross-tenant report permission."))
        # The scope reads use the unscoped through table, so the permission
        # check above binding the ambient tenant cannot truncate the scope.
        if not scheduled_report.scope_requires_authorization():
            raise ValidationError(_("A single-tenant schedule does not need cross-tenant scope approval."))
        scope_tenant_ids = scheduled_report.effective_scope_tenant_ids()
        authorization, _created = cls.objects.update_or_create(
            scheduled_report=scheduled_report,
            defaults={
                "authorized_by": actor,
                "scope_tenant_ids": scope_tenant_ids,
                "approved_at": timezone.now(),
                "revoked_by": None,
                "revoked_at": None,
            },
        )
        return authorization

    @classmethod
    def revoke(cls, scheduled_report, actor):
        """Persist the revocation of an existing scope approval.

        Revocation keeps the row so the approve/revoke history stays visible,
        but marks it void: a revoked approval authorizes nothing. Generation
        fails closed with ``report.scope_unauthorized`` while the schedule
        remains cross-tenant; a schedule wound back to single-tenant runs as
        an ordinary single-tenant schedule.

        Revocation is immediately and permanently effective on write, so the
        actor must hold the cross-tenant permission on every tenant of the
        stored approval. Approve has a generation-time reach backstop;
        revoke does not.
        """
        if not getattr(actor, "is_active", False) or not actor.has_perm("reports.view_cross_tenant_reports"):
            raise PermissionDenied(
                _("Cross-tenant report scope revocation requires the cross-tenant report permission.")
            )
        authorization = cls.objects.filter(scheduled_report=scheduled_report).first()
        if authorization is None:
            raise ValidationError(_("This schedule has no cross-tenant scope approval to revoke."))
        if authorization.revoked_at is not None:
            raise ValidationError(_("This schedule's cross-tenant scope approval is already revoked."))
        Tenant = apps.get_model("organization", "Tenant")
        missing_tenants = [
            tenant
            for tenant in Tenant._base_manager.filter(pk__in=authorization.scope_tenant_ids)
            if not actor.has_perm("reports.view_cross_tenant_reports", obj=tenant)
        ]
        if missing_tenants:
            raise PermissionDenied(
                _("Your permission does not cover these tenants: %(tenants)s. The revocation would not take effect.")
                % {"tenants": ", ".join(tenant.name for tenant in missing_tenants)}
            )
        authorization.revoked_by = actor
        authorization.revoked_at = timezone.now()
        authorization.save(update_fields=["revoked_by", "revoked_at"])
        return authorization

    def is_revoked(self):
        return self.revoked_at is not None

    def __str__(self):
        return f"Scope approval for {self.scheduled_report}"


class ReportGenerationArchive(ChangeLoggingMixin, BaseModel):
    objects = ExplicitScopeManager()

    scheduled_report = models.ForeignKey(
        ScheduledReport, on_delete=models.CASCADE, related_name="archives", verbose_name=_("Scheduled Report")
    )
    generated_at = models.DateTimeField(auto_now_add=True)
    format = models.CharField(max_length=20, verbose_name=_("Format"))
    status = models.CharField(max_length=50, verbose_name=_("Status"))
    error_message = models.TextField(blank=True, verbose_name=_("Error Message"))
    delivery_status = models.CharField(
        max_length=20,
        blank=True,
        default="",
        verbose_name=_("Delivery Status"),
        help_text=_(
            "Outcome of the delivery fan-out for this run: blank (not dispatched or pre-upgrade row), "
            "'none' (no targets configured), 'success', 'partial', or 'failed'."
        ),
    )
    delivery_targets = models.JSONField(
        default=list,
        blank=True,
        verbose_name=_("Delivery Targets"),
        help_text=_(
            "Per-target delivery ledger of this run (email aggregate and one entry per notification "
            "channel). Retry delivery re-attempts only targets recorded as failed, using the recorded "
            "original targets and payloads."
        ),
    )
    generation_scope = models.JSONField(
        default=dict,
        blank=True,
        editable=False,
        verbose_name=_("Generation Scope"),
        help_text=_(
            "Tenant scope snapshot of the archived generation (active tenant, data tenant ids, cross-tenant "
            "flag, approval reference). Retry delivery re-validates this archived scope, so a later scope "
            "change cannot legitimize redelivering an older export."
        ),
    )
    retry_claim_token = models.CharField(
        max_length=64,
        blank=True,
        default="",
        editable=False,
        verbose_name=_("Retry Claim Token"),
    )
    retry_claim_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=_("Retry Claim Expires At"),
    )
    disclosure_text = models.TextField(
        blank=True,
        default="",
        verbose_name=_("Disclosure Text"),
        help_text=_("Scope/truncation disclosure carried by the delivered output, kept for faithful redelivery."),
    )
    file = models.ForeignKey(
        "extras.FileAttachment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="report_archives",
        verbose_name=_("File"),
    )
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="report_archives",
        db_index=True,
        verbose_name=_("Tenant"),
    )

    class Meta:
        ordering = ["-generated_at"]
        verbose_name = _("Report Generation Archive")
        verbose_name_plural = _("Report Generation Archives")

    def __str__(self):
        return f"{self.scheduled_report.name} - {self.generated_at:%Y-%m-%d %H:%M:%S}"

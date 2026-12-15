from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    AllObjectsManager,
    ExplicitScopeAllObjectsManager,
    ExplicitScopeManager,
    ExplicitScopeSoftDeleteManager,
)
from core.mixins import SoftDeleteMixin
from core.models import BaseModel, ChangeLoggingMixin


class NotificationChannel(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    # config holds channel secrets (SMTP password, Slack/Teams webhook URLs with
    # embedded tokens); keep it out of the changelog JSON.
    _change_logging_excluded_fields = ["updated_at", "config"]

    TYPE_EMAIL = "email"
    TYPE_IN_APP = "in_app"
    TYPE_SLACK = "slack"
    TYPE_TEAMS = "teams"

    CHANNEL_TYPE_CHOICES = [
        (TYPE_EMAIL, _("Email")),
        (TYPE_IN_APP, _("In-App")),
        (TYPE_SLACK, _("Slack")),
        (TYPE_TEAMS, _("Microsoft Teams")),
    ]

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    channel_type = models.CharField(max_length=20, choices=CHANNEL_TYPE_CHOICES, verbose_name=_("Channel Type"))
    enabled = models.BooleanField(default=True, verbose_name=_("Enabled"))
    config = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Config"),
        help_text=_("Channel-specific config (SMTP settings, webhook URL, etc.)"),
    )
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="notification_channels",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this channel. Null represents system-wide channels."),
    )

    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Notification Channel")
        verbose_name_plural = _("Notification Channels")
        constraints = [
            models.UniqueConstraint(
                fields=["name"],
                condition=models.Q(deleted_at__isnull=True),
                name="unique_notificationchannel_name_active",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_channel_type_display()})"


def alert_rule_channel_scope_errors(channels, tenant_id):
    """Explain every channel attachment outside the rule's delivery scope.

    A rule notifies only through channels of its own scope: a tenant rule
    through its own tenant's channels, a platform-wide rule through
    platform-wide channels. The dispatch guard treats out-of-scope rows as
    absent (fail closed); the form and API boundaries reject them up front
    with these messages so a configuration that can never deliver fails
    predictably instead of silently (issue #567).
    """
    errors = []
    for channel in channels:
        if channel.tenant_id == tenant_id:
            continue
        if tenant_id is None:
            reason = _("it belongs to a tenant; a platform-wide rule notifies only through platform-wide channels.")
        elif channel.tenant_id is None:
            reason = _("it is platform-wide; a tenant rule notifies only through its own tenant's channels.")
        else:
            reason = _("it belongs to another tenant; a tenant rule notifies only through its own tenant's channels.")
        errors.append(
            _('Channel "%(name)s" cannot deliver for this rule: %(reason)s') % {"name": channel.name, "reason": reason}
        )
    return errors


class AlertRule(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    allow_global_tenant = True

    ALERT_TYPE_LOW_STOCK = "low_stock"
    ALERT_TYPE_UPCOMING_EOL = "upcoming_eol"
    ALERT_TYPE_LICENSE_EXPIRY = "license_expiry"
    ALERT_TYPE_RENEWAL_DUE = "renewal_due"
    ALERT_TYPE_WARRANTY_EXPIRY = "warranty_expiry"
    ALERT_TYPE_AUDIT_OVERDUE = "audit_overdue"

    ALERT_TYPE_CHOICES = [
        (ALERT_TYPE_LOW_STOCK, _("Low Stock Alert")),
        (ALERT_TYPE_UPCOMING_EOL, _("Upcoming EOL Planning")),
        (ALERT_TYPE_LICENSE_EXPIRY, _("License Expiry Alert")),
        (ALERT_TYPE_RENEWAL_DUE, _("Renewal Due Alert")),
        (ALERT_TYPE_WARRANTY_EXPIRY, _("Warranty Expiry Alert")),
        (ALERT_TYPE_AUDIT_OVERDUE, _("Audit Overdue")),
    ]

    SEVERITY_INFO = "info"
    SEVERITY_WARNING = "warning"
    SEVERITY_CRITICAL = "critical"

    SEVERITY_CHOICES = [
        (SEVERITY_INFO, _("Info")),
        (SEVERITY_WARNING, _("Warning")),
        (SEVERITY_CRITICAL, _("Critical")),
    ]

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    alert_type = models.CharField(max_length=50, choices=ALERT_TYPE_CHOICES, verbose_name=_("Alert Type"))
    threshold_value = models.PositiveIntegerField(
        verbose_name=_("Threshold Value"), help_text=_("Limit count or days horizon")
    )
    severity = models.CharField(
        max_length=20, choices=SEVERITY_CHOICES, default=SEVERITY_WARNING, verbose_name=_("Severity")
    )
    is_active = models.BooleanField(
        default=True, verbose_name=_("Is Active"), help_text=_("Inactive rules are not evaluated at all.")
    )
    is_muted = models.BooleanField(
        default=False,
        verbose_name=_("Is Muted"),
        help_text=_("Muted rules still track alerts in the Alert Center but send no channel notifications."),
    )
    renotify_interval_days = models.PositiveIntegerField(
        default=0,
        verbose_name=_("Renotify Interval Days"),
        help_text=_("0 = notify once. N = re-send channel notifications every N days while an alert stays unresolved."),
    )
    last_fired_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=_("When this rule was last evaluated by the engine."),
    )
    channels = models.ManyToManyField(
        NotificationChannel, blank=True, related_name="alert_rules", verbose_name=_("Channels")
    )
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="alert_rules",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this rule. Null represents system-wide rules."),
    )

    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Alert Rule")
        verbose_name_plural = _("Alert Rules")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_alertrule_name_active"
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_alert_type_display()})"

    def get_absolute_url(self):

        return reverse("extras:alertrule_detail", kwargs={"pk": self.pk})


class AlertLog(ChangeLoggingMixin, BaseModel):
    objects = ExplicitScopeManager()
    # Deliberately cross-tenant / unscoped manager for context-independent
    # dedup/auto-resolve in the alert engine ONLY: it spans all tenants, so the
    # engine does not depend on an active scope. NOT named ``all_objects`` on
    # purpose (that name carries a tenant-scoped contract; the Recycle Bin relies
    # on it); this one must never back a tenant-facing view/API.
    unscoped = AllObjectsManager()

    STATUS_ACTIVE = "active"
    STATUS_ACKNOWLEDGED = "acknowledged"
    STATUS_RESOLVED = "resolved"

    STATUS_CHOICES = [
        (STATUS_ACTIVE, _("Active")),
        (STATUS_ACKNOWLEDGED, _("Acknowledged")),
        (STATUS_RESOLVED, _("Resolved")),
    ]

    # Denormalized single-attempt delivery outcome. ``delivery_status``
    # keeps the full per-channel typed payload; this field makes delivery queryable/
    # filterable without JSON lookups and stays truthful under the no-retry policy.
    DELIVERY_OUTCOME_NONE = "none"
    DELIVERY_OUTCOME_PENDING = "pending"
    DELIVERY_OUTCOME_DELIVERED = "delivered"
    DELIVERY_OUTCOME_FAILED = "failed"

    DELIVERY_OUTCOME_CHOICES = [
        (DELIVERY_OUTCOME_NONE, _("No delivery planned")),
        (DELIVERY_OUTCOME_PENDING, _("Dispatch pending")),
        (DELIVERY_OUTCOME_DELIVERED, _("Delivered")),
        (DELIVERY_OUTCOME_FAILED, _("Failed")),
    ]

    rule = models.ForeignKey(AlertRule, on_delete=models.CASCADE, related_name="logs", verbose_name=_("Rule"))
    subject = models.CharField(max_length=255, verbose_name=_("Subject"))
    message = models.TextField(verbose_name=_("Message"))
    severity = models.CharField(
        max_length=20,
        choices=AlertRule.SEVERITY_CHOICES,
        default=AlertRule.SEVERITY_WARNING,
        db_index=True,
        verbose_name=_("Severity"),
    )
    content_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.CASCADE, related_name="alert_logs")
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True, verbose_name=_("Status")
    )
    delivery_status = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Delivery Status"),
        help_text=_(
            "Per-channel typed delivery outcome: {channel_pk: {disposition, operation, "
            "delivery_id, attempted_at, error_class?, message?}} plus dispatch bookkeeping "
            "keys (__dispatch__, __delivery_id__, __no_channels__). Legacy string values "
            "('ok'|'failed'|'error: ...') remain readable."
        ),
    )
    delivery_outcome = models.CharField(
        max_length=20,
        choices=DELIVERY_OUTCOME_CHOICES,
        default=DELIVERY_OUTCOME_NONE,
        db_index=True,
        verbose_name=_("Delivery Outcome"),
        help_text=_("Denormalized single-attempt delivery outcome (none|pending|delivered|failed)."),
    )
    delivery_attempts = models.PositiveIntegerField(
        default=0,
        verbose_name=_("Delivery Attempts"),
        help_text=_(
            "Number of dispatch runs attempted for this alert; each planned dispatch (including "
            "renotification) counts as one fresh attempt."
        ),
    )
    last_delivery_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        verbose_name=_("Last Delivery ID"),
        help_text=_("Stable unique identifier of the most recent dispatch run; unchanged for that run."),
    )
    last_delivery_error = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name=_("Last Delivery Error"),
        help_text=_("Typed error class (or disposition) of the most recent failed channel delivery, if any."),
    )
    last_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Last Notified At"),
        help_text=_("When channel notifications were last dispatched for this alert (drives re-notify)."),
    )
    acknowledged_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="acknowledged_alerts",
        verbose_name=_("Acknowledged By"),
    )
    resolved_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resolved_alerts",
        verbose_name=_("Resolved By"),
    )
    resolution_notes = models.TextField(blank=True, verbose_name=_("Resolution Notes"))
    resolved_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Resolved At"))
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="alert_logs",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this log. Null represents system-wide logs."),
    )
    tenant_resolution_status = models.CharField(
        max_length=20,
        choices=[
            ("not_required", _("Not required")),
            ("resolved", _("Resolved from target")),
            ("global", _("Global target")),
            ("unresolved", _("Unresolved — operator review required")),
        ],
        default="not_required",
        db_index=True,
        verbose_name=_("Tenant Resolution"),
        help_text=_("Reconciliation state for legacy tenant-less alerts."),
    )

    @property
    def content_object_safe(self):
        # Resolve through an unscoped fallback, then enforce the alert tenant.
        try:
            obj = self._resolve_content_object()
            if obj is None or not self._content_object_matches_tenant(obj):
                return None
            return obj
        # broad except: render-degrade: an unresolved alert target must not fail serialization
        except Exception:
            return None

    def _resolve_content_object(self):
        obj = self.content_object
        if obj is not None or not self.content_type or not self.object_id:
            return obj
        model_class = self.content_type.model_class()
        manager = getattr(model_class, "all_objects", None) or model_class._base_manager
        return manager.filter(pk=self.object_id).first()

    def _content_object_matches_tenant(self, obj):
        model_class = self.content_type.model_class() if self.content_type else None
        allows_global = bool(
            getattr(model_class, "allow_global_tenant", False) or getattr(model_class, "changelog_global", False)
        )
        has_tenant, object_tenant_id = self._content_object_tenant_id(obj)
        if not has_tenant:
            # Tenant ownership that cannot be derived from the target itself
            # must never be guessed from the active request context.
            return allows_global
        if object_tenant_id is None and not allows_global:
            return False
        if self.tenant_id is None:
            return object_tenant_id is None
        return object_tenant_id is None or object_tenant_id == self.tenant_id

    @staticmethod
    def _content_object_tenant_id(obj):
        if hasattr(obj, "tenant_id"):
            return True, obj.tenant_id
        if hasattr(obj, "tenant"):
            object_tenant = getattr(obj, "tenant", None)
            return True, getattr(object_tenant, "pk", None)
        return False, None

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("Alert Log")
        verbose_name_plural = _("Alert Logs")
        indexes = [
            models.Index(fields=["content_type", "object_id"], name="core_alertl_content_706751_idx"),
            models.Index(fields=["severity"], name="core_alertl_severit_f0ec11_idx"),
            models.Index(fields=["status"], name="core_alertl_status_b2f47a_idx"),
        ]
        constraints = [
            # At most one OPEN (active/acknowledged) alert per rule+object.
            # Resolved rows are exempt so a cleared condition can legitimately
            # re-fire later. Literal status strings: the class constants are not
            # in scope inside Meta.
            models.UniqueConstraint(
                fields=["rule", "content_type", "object_id"],
                condition=models.Q(status__in=["active", "acknowledged"]),
                name="uniq_open_alert_per_object",
            ),
        ]

    def __str__(self):
        return f"[{self.get_status_display()}] {self.subject}"

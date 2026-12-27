import json

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.context import get_current_user
from core.crypto import decrypt_string, encrypt_string
from core.managers import (
    ExplicitScopeAllObjectsManager,
    ExplicitScopeSoftDeleteManager,
    Scope,
    TenantScopingQuerySet,
)
from core.mixins import SoftDeleteMixin
from core.models import BaseModel, ChangeLoggingMixin
from core.validators import validate_external_url
from extras.models.event_catalog import has_authored_conditions, validate_rule_conditions


# Machine-generated event-bus row. Intentionally NOT change-logged: it is
# append-only, and logging it would write a second ObjectChange for every
# tracked change (plus one more for the processed-flag flip), doubling volume.
class Event(BaseModel):
    ACTION_CREATE = "create"
    ACTION_UPDATE = "update"
    ACTION_DELETE = "delete"
    ACTION_RESTORE = "restore"
    ACTION_CHECKOUT = "checkout"
    ACTION_CHECKIN = "checkin"

    ACTION_CHOICES = [
        (ACTION_CREATE, _("Create")),
        (ACTION_UPDATE, _("Update")),
        (ACTION_DELETE, _("Delete")),
        # Emitted on a soft-delete restore (set -> None). A distinct, subscribable
        # action so EventRules can target restores and the value is a declared choice.
        (ACTION_RESTORE, _("Restore")),
        (ACTION_CHECKOUT, _("Checkout")),
        (ACTION_CHECKIN, _("Checkin")),
    ]

    model = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="events")
    object_id = models.PositiveBigIntegerField(db_index=True)
    content_object = GenericForeignKey("model", "object_id")
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, db_index=True, verbose_name=_("Action"))
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    data = models.JSONField(default=dict, blank=True, verbose_name=_("Data"))
    facts = models.JSONField(default=dict, blank=True, verbose_name=_("Facts"))
    # Immutable, curated object snapshot captured at emission time for opt-in
    # payload profiles. Empty unless an eligible rule targets a snapshot endpoint.
    snapshot = models.JSONField(default=dict, blank=True, verbose_name=_("Snapshot"))
    # Transactional outbox state. The row is written in the business transaction;
    # ``pending`` rows are processed after commit and recovered by the coordinator.
    STATUS_PENDING = "pending"
    STATUS_PROCESSED = "processed"
    STATUS_DEAD = "dead"
    STATUS_CHOICES = [
        (STATUS_PENDING, _("Pending")),
        (STATUS_PROCESSED, _("Processed")),
        (STATUS_DEAD, _("Dead")),
    ]

    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True, verbose_name=_("Status")
    )
    tenant_id = models.PositiveBigIntegerField(
        null=True, blank=True, db_index=True, editable=False, verbose_name=_("Tenant ID")
    )
    actor_id = models.PositiveBigIntegerField(null=True, blank=True, editable=False, verbose_name=_("Actor ID"))
    attempts = models.PositiveSmallIntegerField(default=0, editable=False, verbose_name=_("Attempts"))
    available_at = models.DateTimeField(
        default=timezone.now,
        editable=False,
        verbose_name=_("Available At"),
        help_text=_("Earliest time the coordinator may claim this event; also the claim lease."),
    )
    rule_errors = models.PositiveSmallIntegerField(
        default=0, editable=False, verbose_name=_("Rule Errors"), help_text=_("Rule actions that failed terminally.")
    )
    last_error_class = models.CharField(max_length=64, blank=True, editable=False, verbose_name=_("Last Error Class"))
    processed_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name=_("Processed At"))

    class Meta:
        ordering = ["-timestamp"]
        verbose_name = _("Event")
        verbose_name_plural = _("Events")
        indexes = [
            models.Index(fields=["model", "object_id"], name="core_event_model_i_6d722d_idx"),
            models.Index(fields=["status", "available_at"], name="extras_event_outbox_due_idx"),
        ]

    def __str__(self):
        return f"Event {self.get_action_display()} on {self.content_object}"


class EventRule(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    allow_global_tenant = True

    ACTION_WEBHOOK = "webhook"
    ACTION_NOTIFICATION = "notification"

    ACTION_TYPE_CHOICES = [
        (ACTION_WEBHOOK, _("Webhook")),
        (ACTION_NOTIFICATION, _("Notification")),
    ]

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    model = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="event_rules", verbose_name=_("Model")
    )
    events = models.JSONField(
        default=list, verbose_name=_("Events"), help_text=_("List of event action types, e.g. ['create', 'update']")
    )
    conditions = models.JSONField(
        default=dict, blank=True, verbose_name=_("Conditions"), help_text=_("Optional conditions for rule matching")
    )
    action_type = models.CharField(max_length=20, choices=ACTION_TYPE_CHOICES, verbose_name=_("Action Type"))
    webhook = models.ForeignKey(
        "WebhookEndpoint",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="event_rules",
        verbose_name=_("Webhook"),
        help_text=_(
            "Endpoint to call when the action type is Webhook. Takes precedence over any 'url' in action_config."
        ),
    )
    action_config = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Action Config"),
        help_text=_("Advanced/optional JSON config (notification body, header overrides, etc.)"),
    )
    enabled = models.BooleanField(default=True, verbose_name=_("Enabled"))
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="event_rules",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this rule. Null represents system-wide rules."),
    )

    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Event Rule")
        verbose_name_plural = _("Event Rules")

    def __str__(self):
        return self.name

    @property
    def conditions_withdrawn(self):
        return has_authored_conditions(self.conditions)

    @property
    def conditions_json(self):
        return json.dumps(self.conditions, indent=2)

    def get_absolute_url(self):
        return reverse("extras:eventrule_detail", kwargs={"pk": self.pk})

    def clean(self):
        super().clean()
        if self.action_type == self.ACTION_WEBHOOK and self.webhook_id and self.tenant_id is not None:
            endpoint_tenant_id = self.webhook.tenant_id
            if endpoint_tenant_id is not None and endpoint_tenant_id != self.tenant_id:
                raise ValidationError(
                    {"webhook": _("Webhook endpoint must belong to the same tenant as the rule, or be system-wide.")}
                )
        condition_errors = self._condition_errors()
        if condition_errors:
            raise ValidationError({"conditions": condition_errors})

    def _condition_errors(self):
        existing_rows = []
        if self.pk and not self._state.adding:
            # unscoped: compare the incoming document with the stored row so unchanged legacy rows stay valid.
            existing_rows = list(EventRule._base_manager.filter(pk=self.pk).values_list("conditions", flat=True)[:1])
        tenant_slug = None
        if self.tenant_id is not None:
            try:
                tenant = self.tenant
            except ObjectDoesNotExist:
                tenant = None
            tenant_slug = getattr(tenant, "slug", None)
        return validate_rule_conditions(
            self.conditions,
            self.model if self.model_id else None,
            events=self.events,
            tenant_id=self.tenant_id,
            tenant_slug=tenant_slug,
            existing_conditions=existing_rows[0] if existing_rows else None,
            has_existing=bool(existing_rows),
        )


class WebhookEndpoint(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    allow_global_tenant = True
    # Keep the (encrypted) HMAC secret and the headers — which may carry
    # Authorization tokens — out of the changelog JSON.
    _change_logging_excluded_fields = ["updated_at", "secret", "headers"]

    HTTP_GET = "GET"
    HTTP_POST = "POST"
    HTTP_PUT = "PUT"
    HTTP_PATCH = "PATCH"
    METHOD_CHOICES = [
        (HTTP_GET, "GET"),
        (HTTP_POST, "POST"),
        (HTTP_PUT, "PUT"),
        (HTTP_PATCH, "PATCH"),
    ]

    PAYLOAD_PROFILE_METADATA = "metadata"
    PAYLOAD_PROFILE_SUMMARY = "summary"
    PAYLOAD_PROFILE_DETAILED = "detailed"
    PAYLOAD_PROFILE_CHOICES = [
        (PAYLOAD_PROFILE_METADATA, _("Metadata only")),
        (PAYLOAD_PROFILE_SUMMARY, _("Curated summary")),
        (PAYLOAD_PROFILE_DETAILED, _("Curated detailed")),
    ]

    PAYLOAD_FORMAT_AUTO = "auto"
    PAYLOAD_FORMAT_STANDARD = "standard"
    PAYLOAD_FORMAT_SLACK = "slack"
    PAYLOAD_FORMAT_TEAMS = "teams"
    PAYLOAD_FORMAT_CHOICES = [
        (PAYLOAD_FORMAT_AUTO, _("Automatic (detect from URL)")),
        (PAYLOAD_FORMAT_STANDARD, _("Standard JSON envelope")),
        (PAYLOAD_FORMAT_SLACK, _("Slack Block Kit")),
        (PAYLOAD_FORMAT_TEAMS, _("Microsoft Teams Adaptive Card")),
    ]

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    url = models.URLField(max_length=2000, verbose_name=_("URL"))
    http_method = models.CharField(
        max_length=10, choices=METHOD_CHOICES, default=HTTP_POST, verbose_name=_("HTTP Method")
    )
    headers = models.JSONField(default=dict, blank=True, verbose_name=_("Headers"))
    secret = models.CharField(
        max_length=255, blank=True, verbose_name=_("Secret"), help_text=_("Shared secret for HMAC payload signing")
    )
    enabled = models.BooleanField(default=True, verbose_name=_("Enabled"))
    payload_profile = models.CharField(
        max_length=20,
        choices=PAYLOAD_PROFILE_CHOICES,
        default=PAYLOAD_PROFILE_METADATA,
        verbose_name=_("Payload Profile"),
        help_text=_(
            "Curated object snapshot included in webhook payloads: metadata only (1.x default), summary, or detailed."
        ),
    )
    payload_format = models.CharField(
        max_length=20,
        choices=PAYLOAD_FORMAT_CHOICES,
        default=PAYLOAD_FORMAT_AUTO,
        verbose_name=_("Payload Format"),
        help_text=_(
            "Wire format of the payload: automatic host detection (1.x default), standard JSON envelope, "
            "Slack Block Kit, or Microsoft Teams Adaptive Card."
        ),
    )
    retry_count = models.PositiveSmallIntegerField(
        default=3, verbose_name=_("Retry Count"), help_text=_("Max retry attempts on failure")
    )
    retry_backoff = models.PositiveSmallIntegerField(
        default=60, verbose_name=_("Retry Backoff"), help_text=_("Backoff in seconds between retries")
    )
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="webhook_endpoints",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this endpoint. Null represents system-wide endpoints."),
    )

    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Webhook Endpoint")
        verbose_name_plural = _("Webhook Endpoints")
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "name"],
                condition=models.Q(deleted_at__isnull=True),
                name="unique_webhookendpoint_tenant_name_active",
            )
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("extras:webhookendpoint_detail", kwargs={"pk": self.pk})

    def clean(self):
        super().clean()
        if self.url:
            # SSRF guard at the WRITE boundary (forms/admin/full_clean), not only at dispatch:
            # reject loopback/link-local/private/metadata URLs before they are persisted.
            validate_external_url(self.url)
        if self.tenant_id is None:
            user = get_current_user()
            # UI writes (this check and WebhookEndpointForm) accept superusers and
            # staff as platform administrators, mirroring Django admin access.
            # The generic REST create path (ITAMBoxModelViewSet._tenant_create_kwargs)
            # exempts only superusers from active-tenant binding, so API creates by
            # staff users stay tenant-bound. Aligning both definitions is a separate
            # authorization decision, not a side effect of this feature.
            if user is not None and not (getattr(user, "is_superuser", False) or getattr(user, "is_staff", False)):
                raise ValidationError(_("Only platform administrators can configure system-wide webhook endpoints."))

    def save(self, *args, **kwargs):
        if self.secret and not self.secret.startswith("enc$"):
            self.secret = encrypt_string(self.secret)
        super().save(*args, **kwargs)

    @property
    def secret_decrypted(self) -> str:
        if not self.secret:
            return ""
        if self.secret.startswith("enc$"):
            return decrypt_string(self.secret)
        return self.secret


class WebhookDeliveryQuerySet(TenantScopingQuerySet):
    """Tenant-scoped delivery history with explicit platform visibility."""

    def visible_to(self, user):
        """Return deliveries visible to ``user``, including global rows only for platform users."""

        if user is None or not getattr(user, "is_authenticated", False):
            return self.none()
        if getattr(user, "is_superuser", False):
            # Platform-wide read: tenant=None operational history must stay visible
            # whatever tenant the session selected, so only the explicit platform
            # principal bypasses the scope. A tenant role grant never does.
            return self.model._base_manager.all()
        # Tenant role grants stay bounded to the authorized scope; global rows
        # (tenant=None) are platform history and never reach them.
        return self.for_scope(Scope.current()).filter(tenant__isnull=False)


class WebhookDeliveryManager(models.Manager.from_queryset(WebhookDeliveryQuerySet)):
    """Plain manager exposing the delivery visibility helper; readers scope explicitly."""

    def visible_to(self, user):
        return self.get_queryset().visible_to(user)


class WebhookDelivery(BaseModel):
    objects = WebhookDeliveryManager()
    all_objects = ExplicitScopeAllObjectsManager()

    STATUS_PENDING = "pending"
    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"
    STATUS_DEAD = "dead"
    STATUS_CHOICES = [
        (STATUS_PENDING, _("Pending")),
        (STATUS_SUCCESS, _("Success")),
        (STATUS_FAILED, _("Failed")),
        (STATUS_DEAD, _("Dead")),
    ]

    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="webhook_deliveries",
        db_index=True,
        verbose_name=_("Tenant"),
    )
    endpoint = models.ForeignKey(
        "WebhookEndpoint",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deliveries",
        verbose_name=_("Endpoint"),
    )
    event = models.ForeignKey(
        "Event",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deliveries",
        verbose_name=_("Event"),
    )
    event_rule_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name=_("Event Rule ID"),
        help_text=_("Immutable identifier of the event rule execution that created this delivery."),
    )
    payload_timestamp = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=_("Payload Timestamp"),
        help_text=_("Immutable timestamp used in every attempt of this delivery."),
    )
    target_payload_profile = models.CharField(
        max_length=20,
        choices=WebhookEndpoint.PAYLOAD_PROFILE_CHOICES,
        default=WebhookEndpoint.PAYLOAD_PROFILE_METADATA,
        verbose_name=_("Target Payload Profile"),
        help_text=_("Immutable payload profile snapshotted when this delivery was created."),
    )
    target_payload_format = models.CharField(
        max_length=20,
        choices=WebhookEndpoint.PAYLOAD_FORMAT_CHOICES,
        default=WebhookEndpoint.PAYLOAD_FORMAT_AUTO,
        verbose_name=_("Target Payload Format"),
        help_text=_("Immutable payload format snapshotted when this delivery was created."),
    )
    target_url = models.URLField(max_length=2000, blank=True, verbose_name=_("Target URL"))
    target_http_method = models.CharField(
        max_length=10,
        choices=WebhookEndpoint.METHOD_CHOICES,
        default=WebhookEndpoint.HTTP_POST,
        verbose_name=_("Target HTTP Method"),
    )
    target_headers = models.JSONField(default=dict, blank=True, verbose_name=_("Target Headers"))
    target_secret = models.CharField(max_length=1024, blank=True, verbose_name=_("Target Secret"))
    target_enabled = models.BooleanField(default=True, verbose_name=_("Target Enabled"))
    target_tenant_id = models.PositiveBigIntegerField(null=True, blank=True, verbose_name=_("Target Tenant ID"))
    target_retry_count = models.PositiveSmallIntegerField(default=3, verbose_name=_("Target Retry Count"))
    target_retry_backoff = models.PositiveSmallIntegerField(default=60, verbose_name=_("Target Retry Backoff"))
    delivery_id = models.CharField(max_length=36, unique=True, db_index=True, verbose_name=_("Delivery ID"))
    attempt = models.PositiveIntegerField(default=1, verbose_name=_("Attempt"))
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
        verbose_name=_("Status"),
    )
    response_code = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name=_("Response Code"))
    error_class = models.CharField(max_length=64, blank=True, verbose_name=_("Error Class"))
    error_message = models.TextField(blank=True, verbose_name=_("Error Message"))
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name=_("Next Retry At"))
    test_send = models.BooleanField(default=False, db_index=True, verbose_name=_("Test Send"))
    redelivered_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="redeliveries",
        verbose_name=_("Redelivered From"),
    )
    redelivered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Redelivered By"),
    )
    redelivered_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Redelivered At"))
    attempted_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Attempted At"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Completed At"))
    claim_token = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Claim Token"))
    claim_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        editable=False,
        verbose_name=_("Claim Expires At"),
    )
    dispatch_stale_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        editable=False,
        verbose_name=_("Dispatch Stale At"),
        help_text=_("Recovery coordinator lease for a queued durable delivery."),
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("Webhook Delivery")
        verbose_name_plural = _("Webhook Deliveries")
        indexes = [
            models.Index(fields=["endpoint", "status"]),
            models.Index(fields=["tenant", "status", "created_at"]),
        ]
        constraints = [
            # One original delivery per (event, rule); redeliveries and test sends are separate identities.
            models.UniqueConstraint(
                fields=["event", "event_rule_id"],
                condition=models.Q(event__isnull=False, event_rule_id__isnull=False, redelivered_from__isnull=True),
                name="unique_original_delivery_per_event_rule",
            ),
        ]

    def __str__(self):
        return f"Delivery {self.delivery_id} ({self.status})"

"""External discovery identity links for :class:`Asset` (issue #1260)."""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from core.managers import ExplicitScopeAllObjectsManager, ExplicitScopeSoftDeleteManager
from core.mixins import SoftDeleteMixin
from core.models import BaseModel, ChangeLoggingMixin


class AssetDiscoveryLink(SoftDeleteMixin, ChangeLoggingMixin, BaseModel):
    """One discovery source's identity and telemetry for an asset.

    Multiple sources may observe the same asset; each ``(source, external_id)``
    pair identifies the source-native device, and at most one active link per
    ``(asset, source)`` is kept so re-enrollment surfaces as an explicit
    conflict instead of silent duplication.
    """

    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()

    # High-frequency heartbeat timestamps must not flood ObjectChange.
    _change_logging_excluded_fields = ["updated_at", "last_seen_at"]

    #: Correlates the row with an asset aggregate archive operation so restore
    #: only brings back links this operation archived.
    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.PROTECT,
        related_name="asset_discovery_links",
        db_index=True,
        verbose_name=_("Tenant"),
    )
    asset = models.ForeignKey(
        "assets.Asset",
        on_delete=models.CASCADE,
        related_name="discovery_links",
        db_index=True,
        verbose_name=_("Asset"),
    )
    source = models.CharField(
        max_length=64,
        db_index=True,
        verbose_name=_("Source"),
        help_text=_("Normalized lowercase discovery source slug (e.g. jamf, intune)."),
    )
    external_id = models.CharField(
        max_length=255,
        verbose_name=_("External ID"),
        help_text=_("Source-native unique device identifier."),
    )
    facts = models.JSONField(default=dict, blank=True, verbose_name=_("Facts"))
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name=_("Last Seen At"))
    last_payload_hash = models.CharField(max_length=64, blank=True, editable=False, verbose_name=_("Last Payload Hash"))

    class Meta:
        verbose_name = _("Asset Discovery Link")
        verbose_name_plural = _("Asset Discovery Links")
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "source", "external_id"],
                condition=Q(deleted_at__isnull=True),
                name="uniq_active_tenant_discovery_source_external_id",
            ),
            models.UniqueConstraint(
                fields=["tenant", "asset", "source"],
                condition=Q(deleted_at__isnull=True),
                name="uniq_active_tenant_asset_discovery_source",
            ),
        ]

    def __str__(self):
        return f"{self.source}:{self.external_id} -> {self.asset_id}"

    def clean(self):
        super().clean()
        if self.asset_id and self.tenant_id and self.asset.tenant_id != self.tenant_id:
            raise ValidationError({"asset": _("Selected asset belongs to a different tenant than the discovery link.")})

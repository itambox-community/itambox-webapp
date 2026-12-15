from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    AllObjectsManager,
    ExplicitScopeAllObjectsManager,
    ExplicitScopeSoftDeleteManager,
)
from core.mixins import (
    BookmarkableMixin,
    SoftDeleteMixin,
)
from core.models import DeletableVaultModel, StandardModel


def _default_currency():
    return getattr(settings, "ITAMBOX_DEFAULT_CURRENCY", "EUR")


# Preserve the serialized migration callable path (organization.models._default_currency).
_default_currency.__module__ = "organization.models"


class TenantGroup(StandardModel, SoftDeleteMixin):
    tenant_scope_self = "group"
    # Tenant-scoped via a dedicated branch in filter_by_tenant: a user sees the
    # groups containing a tenant they're a member of, plus those groups'
    # ancestors. Internal tenancy machinery (the descendant walk, middleware
    # group resolution) uses TenantGroup._base_manager to stay unscoped.
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = AllObjectsManager()
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    parent = models.ForeignKey(
        "self", on_delete=models.SET_NULL, related_name="children", blank=True, null=True, verbose_name=_("Parent")
    )
    description = models.TextField(blank=True, verbose_name=_("Description"))
    tags = models.ManyToManyField("extras.Tag", related_name="tenantgroups", blank=True, verbose_name=_("Tags"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Tenant Group")
        verbose_name_plural = _("Tenant Groups")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_tenantgroup_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_tenantgroup_slug_active"
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization:tenantgroup_detail", kwargs={"pk": self.pk})

    def clean(self):
        # Runs on every save via the global pre_save validator — keep it cheap.
        # A parent cycle would send every group-scoped descendant walk in
        # circles (the walks are cycle-tolerant, but the tree would be wrong),
        # so reject it at write time like CostCenter does.

        super().clean()
        if self.parent_id is None:
            return
        if self.pk and self.parent_id == self.pk:
            raise ValidationError({"parent": _("A tenant group cannot be its own parent.")})
        if self.pk:
            visited = set()
            node_id = self.parent_id
            while node_id is not None:
                if node_id == self.pk:
                    raise ValidationError(
                        {"parent": _("Setting this parent would create a cycle in the group hierarchy.")}
                    )
                if node_id in visited:
                    break
                visited.add(node_id)
                node_id = TenantGroup._base_manager.filter(pk=node_id).values_list("parent_id", flat=True).first()


class Tenant(DeletableVaultModel, BookmarkableMixin):
    tenant_scope_self = "tenant"
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    group = models.ForeignKey(
        TenantGroup, on_delete=models.SET_NULL, related_name="tenants", blank=True, null=True, verbose_name=_("Group")
    )
    is_provider = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name=_("Manages other tenants (MSP mode)"),
        help_text=_(
            "Superuser-controlled. When set, this tenant can manage other tenants "
            "and its members can be granted reach into them."
        ),
    )
    managed_by = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="managed_tenants",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Managed by"),
        help_text=_("The managing (provider) tenant. Empty for standalone/root tenants."),
    )
    description = models.TextField(blank=True, verbose_name=_("Description"))
    comments = models.TextField(blank=True, verbose_name=_("Comments"))
    tags = models.ManyToManyField("extras.Tag", related_name="tenants", blank=True, verbose_name=_("Tags"))
    currency = models.CharField(
        max_length=3,
        default=_default_currency,
        verbose_name=_("Display currency"),
        help_text=_("ISO 4217 currency code used for value display (display only, no conversion)."),
    )
    default_depreciation = models.ForeignKey(
        "assets.Depreciation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tenants_defaulting",
        verbose_name=_("Default depreciation policy"),
        help_text=_(
            "Fallback policy applied to all assets that have no type-level schedule and no per-asset override."
        ),
    )
    changelog_retention_days = models.IntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        verbose_name=_("Changelog retention override (days)"),
        help_text=_(
            "Overrides ITAMBOX_CHANGELOG_RETENTION_DAYS for this tenant's ObjectChange "
            "rows only. Blank uses the global setting. 0 = unlimited (legal hold -- this "
            "tenant's changelog is never pruned by prune_changelog)."
        ),
    )

    class Meta:
        ordering = ["name"]
        verbose_name = _("Tenant")
        verbose_name_plural = _("Tenants")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_tenant_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_tenant_slug_active"
            ),
        ]

    def clean(self):
        # Runs on every save via the global pre_save validator — keep it cheap.
        # Depth-1 management tree (decided 2026-07-10): a manager cannot itself be
        # managed, and a managed tenant cannot manage others.

        super().clean()
        if self.managed_by_id:
            if self.managed_by_id == self.pk:
                raise ValidationError({"managed_by": _("A tenant cannot manage itself.")})
            if self.is_provider:
                raise ValidationError(
                    {"is_provider": _("A tenant managed by another tenant cannot manage tenants itself.")}
                )
            manager = self.managed_by
            if not manager.is_provider:
                raise ValidationError(
                    {"managed_by": _("The selected managing tenant must be set to manage other tenants.")}
                )
            if manager.managed_by_id:
                raise ValidationError(
                    {
                        "managed_by": _(
                            "The selected managing tenant is already managed by another tenant. "
                            "Nested management is not supported."
                        )
                    }
                )

        if (
            self.pk
            and (not self.is_provider or self.deleted_at is not None)
            and Tenant._base_manager.filter(
                managed_by_id=self.pk,
                deleted_at__isnull=True,
            ).exists()
        ):
            raise ValidationError(
                {"is_provider": _("Before disabling or deleting this managing tenant, move all tenants it manages.")}
            )

    def get_absolute_url(self):
        return reverse("organization:tenant_detail", kwargs={"pk": self.pk})

    def __str__(self):
        return self.name

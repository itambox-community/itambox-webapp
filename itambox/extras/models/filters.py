from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    ExplicitScopeAllObjectsManager,
    ExplicitScopeSoftDeleteManager,
)
from core.mixins import SoftDeleteMixin
from core.models import BaseModel, ChangeLoggingMixin


class SavedFilter(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    """A named, reusable set of list-view filter parameters.

    Scoped to one ``content_type`` (the model whose list it filters). Owned by a
    tenant (visible only to that tenant) or system-wide when ``tenant`` is null
    (``allow_global_tenant`` — only superusers create global filters). Within a
    tenant a filter is visible to every member when ``shared`` (the default), or
    only to its ``created_by`` owner otherwise.
    """

    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    allow_global_tenant = True

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="saved_filters",
        verbose_name=_("Content Type"),
        help_text=_("The model whose list view this filter applies to."),
    )
    parameters = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Parameters"),
        help_text=_("Stored list-view filter querystring parameters."),
    )
    shared = models.BooleanField(
        default=True,
        verbose_name=_("Shared"),
        help_text=_("Visible to all members of the owning tenant. If unset, only the creator can use it."),
    )
    enabled = models.BooleanField(default=True, verbose_name=_("Enabled"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="saved_filters",
        verbose_name=_("Created By"),
    )
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="saved_filters",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_("The tenant owning this filter. Null represents system-wide filters."),
    )

    archive_operation_id = models.UUIDField(null=True, blank=True, editable=False, verbose_name=_("Archive Operation"))

    class Meta:
        ordering = ["content_type", "name"]
        verbose_name = _("Saved Filter")
        verbose_name_plural = _("Saved Filters")
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "content_type", "name"],
                condition=models.Q(deleted_at__isnull=True),
                name="unique_savedfilter_name_active",
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("extras:savedfilter_detail", kwargs={"pk": self.pk})

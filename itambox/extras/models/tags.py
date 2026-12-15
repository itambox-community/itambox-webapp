from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    AllObjectsManager,
    SoftDeleteManager,
)
from core.mixins import BookmarkableMixin, SoftDeleteMixin
from core.models import BaseModel, ChangeLoggingMixin


class Tag(ChangeLoggingMixin, BaseModel, SoftDeleteMixin, BookmarkableMixin):
    changelog_global = True  # global reference data → changelog attributed to tenant=None
    objects = SoftDeleteManager()
    all_objects = AllObjectsManager()
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    color = models.CharField(max_length=6, blank=True, verbose_name=_("Color"))  # Store hex color without #
    description = models.CharField(max_length=200, blank=True, verbose_name=_("Description"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Tag")
        verbose_name_plural = _("Tags")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_tag_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_tag_slug_active"
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("extras:tag_detail", kwargs={"pk": self.pk})

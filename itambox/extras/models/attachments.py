from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    ExplicitScopeManager,
    instance_tenant,
)
from core.models import BaseModel, ChangeLoggingMixin
from core.validators import validate_file_attachment, validate_image_attachment
from extras.choices import JournalEntryKindChoices


class JournalEntry(ChangeLoggingMixin, BaseModel):
    objects = ExplicitScopeManager()
    # Journal entries are scoped to the tenant (or tenant group) that owns the
    # journaled object (denormalised in the `tenant` / `tenant_group` fields
    # below). allow_global_tenant keeps entries on truly global/shared objects
    # (tenant=None, tenant_group=None) visible to any tenant that can see the
    # object — mirrors the shared-catalogue pattern — while group-scoped entries
    # stay bounded to their group.
    allow_global_tenant = True

    model = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="journal_entries")
    object_id = models.PositiveBigIntegerField(db_index=True)
    content_object = GenericForeignKey("model", "object_id")
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="journal_entries",
        verbose_name=_("User"),
    )
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    comment = models.TextField(verbose_name=_("Comment"))
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="journal_entries",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_(
            "Denormalised owning tenant, derived from the journaled object on save. Null = system/global object."
        ),
    )
    tenant_group = models.ForeignKey(
        "organization.TenantGroup",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="journal_entries",
        db_index=True,
        verbose_name=_("Tenant group"),
        help_text=_(
            "Denormalised owning tenant group, derived from the journaled object on save. "
            "Null = the object is tenant-scoped or system/global."
        ),
    )

    class Meta:
        ordering = ["-created"]
        verbose_name = _("Journal Entry")
        verbose_name_plural = _("Journal Entries")
        indexes = [
            models.Index(fields=["model", "object_id"], name="core_journa_model_i_3f2f97_idx"),
        ]

    def __str__(self):
        return f"Journal entry on {self.content_object} by {self.user}"

    @property
    def kind(self):
        override = getattr(self, "_kind_override", None)
        if override is not None:
            return override
        if (self.comment or "").startswith("Custody receipt flagged:"):
            return JournalEntryKindChoices.WARNING
        return JournalEntryKindChoices.INFO

    def get_kind_display(self):
        return self.kind.label

    def save(self, *args, **kwargs):
        # Denormalise the owning tenant/tenant group from the journaled object
        # so entries can be scoped (a GFK alone can't be filtered in the ORM).
        # The object's scope is authoritative — derive it on every save so the
        # UI, REST and seed create paths all agree regardless of ambient context.
        parent = self.content_object
        if parent is not None:
            self.tenant = instance_tenant(parent)
            self.tenant_group = getattr(parent, "tenant_group", None)
        super().save(*args, **kwargs)


class Bookmark(BaseModel):
    # Personal pin — intentionally NOT change-logged: no audit value, and with no
    # tenant of its own the changelog would mis-attribute to the ambient tenant.
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bookmarks", verbose_name=_("User")
    )
    model = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("model", "object_id")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        verbose_name = _("Bookmark")
        verbose_name_plural = _("Bookmarks")
        indexes = [
            models.Index(fields=["user", "model", "object_id"], name="core_bookma_user_id_69a2d6_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "model", "object_id"], name="core_bookmark_unique_user_model_object"
            )
        ]

    def __str__(self):
        return f"Bookmark by {self.user} on {self.content_object}"


class ObjectWatch(BaseModel):
    """Notify the user on every change to the watched object (bell / Watch feature)."""

    # Personal subscription — intentionally NOT change-logged: no audit value, and
    # no tenant of its own to attribute the change to.
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="watches", verbose_name=_("User")
    )
    model = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("model", "object_id")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        verbose_name = _("Object Watch")
        verbose_name_plural = _("Object Watches")
        indexes = [
            models.Index(fields=["user", "model", "object_id"], name="extras_watch_user_id_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "model", "object_id"], name="extras_objectwatch_unique_user_model_object"
            )
        ]

    def __str__(self):
        return f"Watch by {self.user} on {self.content_object}"


class ImageAttachment(ChangeLoggingMixin, BaseModel):
    # Attribute the changelog to the parent object's tenant (None for global
    # parents) via the generic FK, instead of the ambient request tenant.
    changelog_tenant_lookup = "content_object__tenant"

    model = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="image_attachments")
    object_id = models.PositiveBigIntegerField(db_index=True)
    content_object = GenericForeignKey("model", "object_id")
    image = models.ImageField(
        upload_to="attachments/images/", validators=[validate_image_attachment], verbose_name=_("Image")
    )
    name = models.CharField(max_length=255, blank=True, verbose_name=_("Name"))
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        verbose_name = _("Image Attachment")
        verbose_name_plural = _("Image Attachments")
        indexes = [
            models.Index(fields=["model", "object_id"], name="core_imagea_model_i_684849_idx"),
        ]

    def __str__(self):
        return self.name or f"Image {self.pk}"

    def get_serve_url(self):
        # Serve through the authenticated, tenant-scoped proxy rather than the
        # raw MEDIA_URL (which the web server exposes with no access control).
        return reverse("image_attachment_serve", kwargs={"pk": self.pk})


class FileAttachment(ChangeLoggingMixin, BaseModel):
    # Attribute the changelog to the parent object's tenant (None for global
    # parents) via the generic FK, instead of the ambient request tenant.
    changelog_tenant_lookup = "content_object__tenant"

    model = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="file_attachments")
    object_id = models.PositiveBigIntegerField(db_index=True)
    content_object = GenericForeignKey("model", "object_id")
    file = models.FileField(
        upload_to="attachments/files/", validators=[validate_file_attachment], verbose_name=_("File")
    )
    name = models.CharField(max_length=255, blank=True, verbose_name=_("Name"))
    mime_type = models.CharField(max_length=100, blank=True, verbose_name=_("MIME Type"))
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        verbose_name = _("File Attachment")
        verbose_name_plural = _("File Attachments")
        indexes = [
            models.Index(fields=["model", "object_id"], name="core_fileat_model_i_c8edb4_idx"),
        ]

    def __str__(self):
        return self.name or f"File {self.pk}"

    def get_download_url(self):
        # Download through the authenticated, tenant-scoped proxy (forces
        # attachment + nosniff) instead of the raw MEDIA_URL.
        return reverse("file_attachment_download", kwargs={"pk": self.pk})

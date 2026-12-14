from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    AllObjectsManager,
    ExplicitScopeAllObjectsManager,
    ExplicitScopeSoftDeleteManager,
    SoftDeleteManager,
)
from core.mixins import (
    BookmarkableMixin,
    CustomFieldDataMixin,
    SoftDeleteMixin,
    SubscribableMixin,
)
from core.models import DeletableVaultModel, StandardModel
from organization.models.tenancy import Tenant


class Region(StandardModel, SoftDeleteMixin):
    changelog_global = True  # global reference data → changelog attributed to tenant=None
    objects = SoftDeleteManager()
    all_objects = AllObjectsManager()
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="children",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Parent"),
    )
    description = models.TextField(blank=True, verbose_name=_("Description"))
    tags = models.ManyToManyField("extras.Tag", related_name="regions", blank=True, verbose_name=_("Tags"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Region")
        verbose_name_plural = _("Regions")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_region_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_region_slug_active"
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization:region_detail", kwargs={"pk": self.pk})


class SiteGroup(StandardModel, SoftDeleteMixin):
    changelog_global = True  # global reference data → changelog attributed to tenant=None
    objects = SoftDeleteManager()
    all_objects = AllObjectsManager()
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    parent = models.ForeignKey(
        "self", on_delete=models.SET_NULL, related_name="children", blank=True, null=True, verbose_name=_("Parent")
    )
    description = models.TextField(blank=True, verbose_name=_("Description"))
    tags = models.ManyToManyField("extras.Tag", related_name="sitegroups", blank=True, verbose_name=_("Tags"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Site Group")
        verbose_name_plural = _("Site Groups")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_sitegroup_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_sitegroup_slug_active"
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization:sitegroup_detail", kwargs={"pk": self.pk})


class Site(DeletableVaultModel, BookmarkableMixin):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    STATUS_PLANNED = "planned"
    STATUS_STAGING = "staging"
    STATUS_ACTIVE = "active"
    STATUS_DECOMMISSIONING = "decommissioning"
    STATUS_RETIRED = "retired"
    STATUS_CHOICES = [
        (STATUS_PLANNED, _("Planned")),
        (STATUS_STAGING, _("Staging")),
        (STATUS_ACTIVE, _("Active")),
        (STATUS_DECOMMISSIONING, _("Decommissioning")),
        (STATUS_RETIRED, _("Retired")),
    ]

    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    status = models.CharField(
        max_length=50, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True, verbose_name=_("Status")
    )
    # Use local models for FKs within the app
    region = models.ForeignKey(
        Region,
        on_delete=models.SET_NULL,
        related_name="sites",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Region"),
    )
    group = models.ForeignKey(
        SiteGroup,
        on_delete=models.SET_NULL,
        related_name="sites",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Group"),
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="sites",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Tenant"),
    )
    facility = models.CharField(max_length=100, blank=True, verbose_name=_("Facility"))
    time_zone = models.CharField(
        max_length=63, blank=True, verbose_name=_("Time Zone")
    )  # Consider using timezone_field package later
    description = models.CharField(max_length=200, blank=True, verbose_name=_("Description"))
    physical_address = models.CharField(max_length=200, blank=True, verbose_name=_("Physical Address"))
    shipping_address = models.CharField(max_length=200, blank=True, verbose_name=_("Shipping Address"))
    latitude = models.DecimalField(max_digits=8, decimal_places=6, blank=True, null=True, verbose_name=_("Latitude"))
    longitude = models.DecimalField(max_digits=9, decimal_places=6, blank=True, null=True, verbose_name=_("Longitude"))
    comments = models.TextField(blank=True, verbose_name=_("Comments"))
    tags = models.ManyToManyField("extras.Tag", related_name="sites", blank=True, verbose_name=_("Tags"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Site")
        verbose_name_plural = _("Sites")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_site_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_site_slug_active"
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization:site_detail", kwargs={"pk": self.pk})


class Location(CustomFieldDataMixin, SubscribableMixin, StandardModel, SoftDeleteMixin):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    STATUS_PLANNED = "planned"
    STATUS_STAGING = "staging"
    STATUS_ACTIVE = "active"
    STATUS_DECOMMISSIONING = "decommissioning"
    STATUS_RETIRED = "retired"
    STATUS_CHOICES = [
        (STATUS_PLANNED, _("Planned")),
        (STATUS_STAGING, _("Staging")),
        (STATUS_ACTIVE, _("Active")),
        (STATUS_DECOMMISSIONING, _("Decommissioning")),
        (STATUS_RETIRED, _("Retired")),
    ]

    site = models.ForeignKey(
        "Site",  # Use string reference
        on_delete=models.PROTECT,  # Or PROTECT if locations shouldn't be deleted when site is
        related_name="locations",
        db_index=True,
        verbose_name=_("Site"),
        # null=True # REMOVED temporary null
        # No blank=True as per requirements
    )
    name = models.CharField(
        max_length=100, db_index=True, verbose_name=_("Name")
    )  # Changed max_length based on Site/Region etc.
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    status = models.CharField(
        max_length=50, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True, verbose_name=_("Status")
    )
    parent = models.ForeignKey(
        "self", on_delete=models.SET_NULL, related_name="children", blank=True, null=True, verbose_name=_("Parent")
    )
    tenant = models.ForeignKey(
        "Tenant",
        on_delete=models.PROTECT,
        related_name="locations",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Tenant"),
    )
    facility = models.CharField(max_length=100, blank=True, verbose_name=_("Facility"))
    description = models.TextField(
        blank=True, verbose_name=_("Description")
    )  # Using TextField for potentially longer descriptions
    tags = models.ManyToManyField("extras.Tag", related_name="locations", blank=True, verbose_name=_("Tags"))

    class Meta:
        ordering = ["site", "name"]
        verbose_name = _("Location")
        verbose_name_plural = _("Locations")
        constraints = [
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_location_slug_active"
            ),
        ]

    def __str__(self):
        # Consider showing parent hierarchy later if needed
        return self.name

    def get_absolute_url(self):
        return reverse("organization:location_detail", kwargs={"pk": self.pk})

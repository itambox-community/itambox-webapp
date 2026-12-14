from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.managers import (
    AllObjectsManager,
    ExplicitScopeAllObjectsManager,
    ExplicitScopeSoftDeleteManager,
    Scope,
    SoftDeleteManager,
    TenantScopeDeclaration,
    tenant_scope_declaration,
)
from core.mixins import (
    AutoSlugMixin,
    CustomFieldDataMixin,
    SoftDeleteMixin,
    SubscribableMixin,
)
from core.models import BaseModel, ChangeLoggingMixin, StandardModel
from organization.models.tenancy import Tenant


class AssetHolder(CustomFieldDataMixin, SubscribableMixin, StandardModel, SoftDeleteMixin):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,  # Keep holder if user is deleted, set user link to null
        related_name="asset_holder_profiles",  # Custom related_name
        blank=True,
        null=True,
        verbose_name=_("User"),
    )
    first_name = models.CharField(max_length=100, verbose_name=_("First Name"))
    last_name = models.CharField(max_length=100, verbose_name=_("Last Name"))
    upn = models.CharField(max_length=255, verbose_name=_("User Principal Name"))
    email = models.EmailField(blank=True, verbose_name=_("Email"))
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="asset_holders",
        db_index=True,
        verbose_name=_("Tenant"),
    )
    description = models.TextField(blank=True, verbose_name=_("Description"))
    comments = models.TextField(blank=True, verbose_name=_("Comments"))
    tags = models.ManyToManyField(
        "extras.Tag", blank=True, related_name="organization_assetholders", verbose_name=_("Tags")
    )  # M2M to extras.Tag

    class Meta:
        ordering = ["last_name", "first_name", "upn"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "user"],
                condition=models.Q(deleted_at__isnull=True),
                name="unique_tenant_user_profile",
            ),
            models.UniqueConstraint(
                fields=["tenant", "upn"], condition=models.Q(deleted_at__isnull=True), name="unique_tenant_upn"
            ),
        ]
        verbose_name = _("Asset Holder")
        verbose_name_plural = _("Asset Holders")

    @property
    def checked_out_assets(self):
        AssetAssignment = apps.get_model("assets", "AssetAssignment")

        return AssetAssignment.objects.filter(assigned_user=self, is_active=True)

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.upn})"

    def get_absolute_url(self):
        # Assuming you'll have a detail view named 'assetholder_detail'
        return reverse("organization:assetholder_detail", kwargs={"pk": self.pk})


class ContactRole(AutoSlugMixin, StandardModel, SoftDeleteMixin):
    changelog_global = True  # global reference data → changelog attributed to tenant=None
    objects = SoftDeleteManager()
    all_objects = AllObjectsManager()
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    description = models.TextField(blank=True, verbose_name=_("Description"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Contact Role")
        verbose_name_plural = _("Contact Roles")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(deleted_at__isnull=True), name="unique_contactrole_name_active"
            ),
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at__isnull=True), name="unique_contactrole_slug_active"
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization:contactrole_detail", kwargs={"pk": self.pk})


class Contact(CustomFieldDataMixin, StandardModel, SoftDeleteMixin):
    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    # Hybrid tenancy: tenant=None is a global/shared contact (manufacturers,
    # service desks) visible to every tenant; a set tenant makes the contact
    # private to that tenant. allow_global_tenant surfaces the tenant=None rows
    # under tenant scoping. Changelog attribution follows the `tenant` field
    # automatically (None → global, surfaced via ObjectChange.allow_global_tenant).
    allow_global_tenant = True

    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="contacts",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_(
            "Owning tenant. Leave blank for a global/shared contact "
            "(e.g. a manufacturer or service desk) visible to all tenants."
        ),
    )
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    title = models.CharField(max_length=100, blank=True, verbose_name=_("Title"))
    phone = models.CharField(max_length=50, blank=True, verbose_name=_("Phone"))
    email = models.EmailField(blank=True, verbose_name=_("Email"))
    web_url = models.URLField(blank=True, verbose_name=_("Web URL"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    comments = models.TextField(blank=True, verbose_name=_("Comments"))
    tags = models.ManyToManyField(
        "extras.Tag", blank=True, related_name="organization_contacts", verbose_name=_("Tags")
    )

    class Meta:
        ordering = ["name"]
        verbose_name = _("Contact")
        verbose_name_plural = _("Contacts")

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization:contact_detail", kwargs={"pk": self.pk})


def _visible_assignment_targets(model, scope):
    """Rows of ``model`` an assignment may point at in ``scope``, or ``None``.

    A model whose default manager scopes (``for_scope``) answers for itself. A
    tenantless global catalogue (no scoping declaration, no ``tenant``
    attribute, e.g. Manufacturer) is visible as a whole. Everything else (an
    unknown content type, a tenant-bearing model without a scoping manager, a
    non-integer primary key that ``object_id`` cannot hold) returns ``None`` so
    the caller leaves it out: an unscopable target never widens the result.
    """
    if model is None:
        return None
    pk = model._meta.pk
    if not isinstance(getattr(pk, "target_field", pk), models.IntegerField):
        return None
    queryset = model._default_manager.all()
    if hasattr(queryset, "for_scope"):
        return queryset.for_scope(scope)
    if tenant_scope_declaration(model).strategy == TenantScopeDeclaration.NONE and not hasattr(model, "tenant"):
        return queryset
    return None


class ContactAssignmentQuerySet(models.QuerySet):
    def visible_in(self, scope, content_type=None):
        """Assignments readable in ``scope``.

        ContactAssignment has no tenant column: it is visible only when BOTH
        its generic-FK target and its contact are visible in ``scope``. The
        target is resolved per referenced content type through that model's
        scoped default manager (a subquery, nothing is materialised); the
        contact through ``Contact.objects.for_scope``. The default manager stays
        unfiltered; every reader passes the scope explicitly.

        ``content_type`` pins the target type when the caller already knows it
        (for example the manufacturer-contacts prefetch). That avoids an extra
        ContentType lookup without widening the scope.
        """
        if scope.kind == Scope.SYSTEM:
            return self
        if scope.kind == Scope.DENIED:
            return self.none()
        allowed = models.Q(pk__in=[])
        if content_type is None:
            content_types = ContentType.objects.filter(pk__in=self.order_by().values("content_type"))
        else:
            content_types = [content_type]
        for content_type in content_types:
            targets = _visible_assignment_targets(content_type.model_class(), scope)
            if targets is not None:
                allowed |= models.Q(content_type=content_type, object_id__in=targets.values("pk"))
        return self.filter(allowed, contact__in=Contact.objects.for_scope(scope).values("pk"))


class ContactAssignment(ChangeLoggingMixin, BaseModel):
    objects = models.Manager.from_queryset(ContactAssignmentQuerySet)()

    contact = models.ForeignKey(
        Contact, on_delete=models.CASCADE, related_name="assignments", verbose_name=_("Contact")
    )
    role = models.ForeignKey(ContactRole, on_delete=models.PROTECT, related_name="assignments", verbose_name=_("Role"))
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    assigned_object = GenericForeignKey("content_type", "object_id")
    priority = models.CharField(
        max_length=50,
        choices=[
            ("primary", _("Primary")),
            ("secondary", _("Secondary")),
            ("tertiary", _("Tertiary")),
            ("inactive", _("Inactive")),
        ],
        blank=True,
        verbose_name=_("Priority"),
    )

    class Meta:
        ordering = ["contact", "role", "content_type", "object_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["contact", "role", "content_type", "object_id"], name="organization_contactassignment_unique"
            )
        ]
        verbose_name = _("Contact Assignment")
        verbose_name_plural = _("Contact Assignments")

    @property
    def tenant(self):
        # Contact is hybrid-tenant-scoped (a `tenant` field, tenant=None for
        # global/shared rows), but an assignment's own tenant is still derived
        # from the generic-FK target, not from `self.contact.tenant` — the
        # target is what StrictTenantPermission must bound the assignment to.
        # Exposing `tenant` lets StrictTenantPermission enforce the object-level
        # boundary on detail/mutation: it compares obj.tenant to the request's
        # active tenant. Targets with no tenant (global/shared catalogue rows)
        # return None and remain accessible, matching validate_gfk_target_tenant.
        obj = self.assigned_object
        return getattr(obj, "tenant", None) if obj is not None else None

    def __str__(self):
        return f"{self.contact} ({self.role}) assigned to {self.assigned_object}"


class CostCenter(AutoSlugMixin, CustomFieldDataMixin, StandardModel, SoftDeleteMixin):
    """
    Represents a cost center or department.  A top-level instance (parent=None)
    is a cost center; a child instance is a department within that cost center.
    The same model handles both via the optional self-referential parent.
    """

    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()

    tenant = models.ForeignKey(
        "Tenant",
        on_delete=models.PROTECT,
        related_name="cost_centers",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Tenant"),
    )
    name = models.CharField(max_length=100, db_index=True, verbose_name=_("Name"))
    slug = models.SlugField(max_length=100, verbose_name=_("Slug"))
    code = models.CharField(
        max_length=50,
        db_index=True,
        help_text=_('Short identifier for this cost center (e.g. "CC-100").'),
        verbose_name=_("Code"),
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="children",
        null=True,
        blank=True,
        db_index=True,
        verbose_name=_("Parent"),
    )
    description = models.TextField(blank=True, verbose_name=_("Description"))
    is_active = models.BooleanField(default=True, db_index=True, verbose_name=_("Is Active"))

    class Meta:
        ordering = ["name"]
        verbose_name = _("Cost Center")
        verbose_name_plural = _("Cost Centers")
        constraints = [
            # code unique per active tenant (soft-delete-aware)
            models.UniqueConstraint(
                fields=["tenant", "code"],
                condition=models.Q(deleted_at__isnull=True),
                name="organization_costcenter_unique_tenant_code_active",
            ),
            models.UniqueConstraint(
                fields=["slug"],
                condition=models.Q(deleted_at__isnull=True),
                name="organization_costcenter_unique_slug_active",
            ),
        ]

    def __str__(self):
        return f"{self.code} – {self.name}" if self.code else self.name

    def get_absolute_url(self):
        return reverse("organization:costcenter_detail", kwargs={"pk": self.pk})

    @property
    def depth(self):
        """Zero-based depth in the hierarchy (0 = top-level cost center)."""
        level = 0
        node = self
        while node.parent_id is not None:
            node = node.parent
            level += 1
            if level > 50:  # guard against accidental cycles in DB
                break
        return level

    @property
    def full_path(self):
        """Slash-joined name path from root to this node."""
        parts = [self.name]
        node = self
        visited = {self.pk}
        while node.parent_id is not None:
            node = node.parent
            if node.pk in visited:
                break
            visited.add(node.pk)
            parts.insert(0, node.name)
        return " / ".join(parts)

    def clean(self):

        if self.parent_id is None:
            return
        # Self-parent guard
        if self.pk and self.parent_id == self.pk:
            raise ValidationError({"parent": _("A cost center cannot be its own parent.")})
        # Ancestor-cycle guard
        if self.pk:
            visited = set()
            node = self.parent
            while node is not None:
                if node.pk == self.pk:
                    raise ValidationError({"parent": _("Setting this parent would create a cycle in the hierarchy.")})
                if node.pk in visited:
                    break
                visited.add(node.pk)
                node = node.parent

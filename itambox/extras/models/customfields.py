from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.deletion import ProtectedError
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.models import BaseModel, ChangeLoggingMixin
from extras.definition_contract import validate_custom_field_definition_contract

DEFINITION_NAMESPACE_RE = r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"
_DEFINITION_NAMESPACE_VALIDATOR = RegexValidator(DEFINITION_NAMESPACE_RE)


class _DefinitionIdentityMixin(models.Model):
    """Lifecycle, immutable identity and permanent-row behavior for definitions."""

    LIFECYCLE_ACTIVE = "active"
    LIFECYCLE_DEPRECATED = "deprecated"
    LIFECYCLE_CHOICES = [
        (LIFECYCLE_ACTIVE, _("Active")),
        (LIFECYCLE_DEPRECATED, _("Deprecated")),
    ]

    version = models.PositiveIntegerField(default=1)
    lifecycle = models.CharField(max_length=16, choices=LIFECYCLE_CHOICES, default=LIFECYCLE_ACTIVE)
    deprecated_at = models.DateTimeField(null=True, blank=True)

    immutable_fields = ()

    class Meta:
        abstract = True

    def _validate_immutable_fields(self):
        if not self.pk:
            return
        previous = type(self).objects.filter(pk=self.pk).values(*self.immutable_fields).first()
        if previous is None:
            return
        changed = {
            field: _("This value is immutable after creation.")
            for field in self.immutable_fields
            if previous[field] != getattr(self, field)
        }
        if changed:
            raise ValidationError(changed)

    def delete(self, *args, **kwargs):
        """Reusable definition identities are retired, never deleted."""
        raise ProtectedError(
            f"{self._meta.verbose_name} identities are permanent; deprecate the row instead.",
            {self},
        )

    def save(self, *args, **kwargs):
        self._validate_immutable_fields()
        return super().save(*args, **kwargs)


class _ManagedDefinitionMixin(_DefinitionIdentityMixin):
    MANAGEMENT_CORE = "core"
    MANAGEMENT_LIBRARY = "library"
    MANAGEMENT_LOCAL = "local"
    MANAGEMENT_KIND_CHOICES = [
        (MANAGEMENT_CORE, _("Core")),
        (MANAGEMENT_LIBRARY, _("Library")),
        (MANAGEMENT_LOCAL, _("Local")),
    ]

    management_kind = models.CharField(max_length=16, choices=MANAGEMENT_KIND_CHOICES, default=MANAGEMENT_LOCAL)

    class Meta:
        abstract = True


class CustomFieldChoiceSet(_ManagedDefinitionMixin, ChangeLoggingMixin, BaseModel):
    changelog_global = True
    objects = models.Manager()

    namespace = models.CharField(
        max_length=62,
        validators=[_DEFINITION_NAMESPACE_VALIDATOR],
    )
    slug = models.CharField(
        max_length=127,
        validators=[RegexValidator(r"^[a-z0-9][a-z0-9._-]{0,126}$")],
    )
    label = models.CharField(max_length=200)
    connector_identity = models.CharField(max_length=71, null=True, blank=True, db_index=True)
    replaced_by = models.CharField(max_length=190, null=True, blank=True)

    immutable_fields = ("namespace", "slug", "connector_identity")

    class Meta:
        ordering = ["namespace", "slug"]
        constraints = [
            models.UniqueConstraint(fields=["namespace", "slug"], name="unique_customfieldchoiceset_identity"),
        ]

    def __str__(self):
        return f"{self.namespace}/{self.slug}"


class CustomFieldChoice(_DefinitionIdentityMixin, ChangeLoggingMixin, BaseModel):
    changelog_global = True
    objects = models.Manager()

    choice_set = models.ForeignKey(CustomFieldChoiceSet, on_delete=models.CASCADE, related_name="choices")
    key = models.CharField(
        max_length=63,
        validators=[RegexValidator(r"^[a-z0-9][a-z0-9_]{0,62}$")],
    )
    label = models.CharField(max_length=200)
    position = models.PositiveIntegerField()
    replaced_by = models.CharField(max_length=254, null=True, blank=True)

    immutable_fields = ("choice_set_id", "key")

    class Meta:
        ordering = ["position", "key"]
        constraints = [
            models.UniqueConstraint(fields=["choice_set", "key"], name="unique_customfieldchoice_key"),
            models.UniqueConstraint(
                fields=["choice_set", "position"],
                name="unique_customfieldchoice_position",
                deferrable=models.Deferrable.DEFERRED,
            ),
            models.CheckConstraint(
                condition=models.Q(position__gte=1, position__lte=1000000),
                name="customfieldchoice_position_range",
            ),
        ]

    def __str__(self):
        return self.label


class CustomField(_ManagedDefinitionMixin, ChangeLoggingMixin, BaseModel):
    changelog_global = True  # global config → changelog attributed to tenant=None
    objects = models.Manager()
    FIELD_TYPE_TEXT = "text"
    FIELD_TYPE_INTEGER = "integer"
    FIELD_TYPE_DECIMAL = "decimal"
    FIELD_TYPE_DATE = "date"
    FIELD_TYPE_BOOLEAN = "boolean"
    FIELD_TYPE_SINGLE_SELECT = "single-select"
    FIELD_TYPE_MULTI_SELECT = "multi-select"
    FIELD_TYPE_CHOICES = [
        (FIELD_TYPE_TEXT, _("Text")),
        (FIELD_TYPE_INTEGER, _("Integer")),
        (FIELD_TYPE_DECIMAL, _("Decimal")),
        (FIELD_TYPE_DATE, _("Date")),
        (FIELD_TYPE_BOOLEAN, _("Boolean")),
        (FIELD_TYPE_SINGLE_SELECT, _("Single select")),
        (FIELD_TYPE_MULTI_SELECT, _("Multi select")),
    ]

    ACTIVATION_COMPOSED = "composed"
    ACTIVATION_GLOBAL = "global"
    ACTIVATION_CHOICES = [
        (ACTIVATION_COMPOSED, _("Composed")),
        (ACTIVATION_GLOBAL, _("Global")),
    ]

    name = models.CharField(
        max_length=64,
        validators=[RegexValidator(r"^[a-z][a-z0-9_]{0,63}$")],
        verbose_name=_("Field Name"),
        help_text=_("Stable JSON key (e.g. sim_card_number)"),
    )
    namespace = models.CharField(
        max_length=62,
        default="local",
        validators=[_DEFINITION_NAMESPACE_VALIDATOR],
    )
    connector_identity = models.CharField(max_length=71, null=True, blank=True, db_index=True)
    label = models.CharField(max_length=200, db_index=True, verbose_name=_("Display Label"))
    help_text = models.TextField(max_length=4096, blank=True, default="")
    field_type = models.CharField(
        max_length=16, choices=FIELD_TYPE_CHOICES, default=FIELD_TYPE_TEXT, db_index=True, verbose_name=_("Field Type")
    )
    activation = models.CharField(
        max_length=16,
        choices=ACTIVATION_CHOICES,
        db_index=True,
        verbose_name=_("Activation"),
    )
    quantity_kind = models.CharField(max_length=32, null=True, blank=True)
    canonical_unit = models.CharField(max_length=16, null=True, blank=True)
    minimum_value = models.DecimalField(max_digits=24, decimal_places=6, null=True, blank=True)
    maximum_value = models.DecimalField(max_digits=24, decimal_places=6, null=True, blank=True)
    regex = models.CharField(max_length=256, null=True, blank=True)
    decimal_scale = models.PositiveSmallIntegerField(null=True, blank=True)
    max_values = models.PositiveSmallIntegerField(null=True, blank=True)
    text_max_length = models.PositiveSmallIntegerField(null=True, blank=True)
    validation_rule = models.CharField(max_length=32, null=True, blank=True)
    required = models.BooleanField(default=False, db_index=True, verbose_name=_("Required"))
    nullable = models.BooleanField(default=False)
    mappings = models.JSONField(default=list, blank=True)
    choice_set = models.ForeignKey(
        CustomFieldChoiceSet,
        on_delete=models.PROTECT,
        related_name="fields",
        null=True,
        blank=True,
    )
    replaced_by = models.CharField(max_length=190, null=True, blank=True)
    object_types = models.ManyToManyField(
        "contenttypes.ContentType",
        related_name="custom_fields",
        blank=True,
        verbose_name=_("Object Types"),
        help_text=_(
            "The model(s) this field applies to. A field applying to Asset Type "
            "describes a hardware specification; one applying to Asset describes "
            "a per-device detail."
        ),
    )

    class Meta:
        ordering = ["label"]
        verbose_name = _("Custom Field")
        verbose_name_plural = _("Custom Fields")
        constraints = [
            models.UniqueConstraint(fields=["name"], name="unique_customfield_name"),
            models.CheckConstraint(
                condition=models.Q(activation__in=["composed", "global"]),
                name="customfield_activation_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(minimum_value__isnull=True)
                | models.Q(maximum_value__isnull=True)
                | models.Q(minimum_value__lte=models.F("maximum_value")),
                name="customfield_minimum_lte_maximum",
            ),
            models.CheckConstraint(
                condition=models.Q(decimal_scale__isnull=True) | models.Q(decimal_scale__lte=6),
                name="customfield_decimal_scale_range",
            ),
            models.CheckConstraint(
                condition=models.Q(max_values__isnull=True) | models.Q(max_values__gte=1, max_values__lte=64),
                name="customfield_max_values_range",
            ),
            models.CheckConstraint(
                condition=models.Q(text_max_length__isnull=True)
                | models.Q(text_max_length__gte=1, text_max_length__lte=4096),
                name="customfield_text_length_range",
            ),
        ]

    immutable_fields = (
        "name",
        "namespace",
        "field_type",
        "quantity_kind",
        "canonical_unit",
        "minimum_value",
        "maximum_value",
        "regex",
        "decimal_scale",
        "max_values",
        "text_max_length",
        "validation_rule",
        "nullable",
        "choice_set_id",
        "connector_identity",
    )

    def __str__(self):
        return f"{self.label} ({self.get_field_type_display()})"

    def clean(self):
        super().clean()
        object_types = self.object_types.all() if self.pk else None
        self.validate_definition_contract(object_types=object_types)
        if self.activation == self.ACTIVATION_GLOBAL and self.pk and self.fieldset_memberships.exists():
            raise ValidationError({"activation": _("A field with memberships cannot be global.")})

    def validate_definition_contract(self, *, object_types=None):
        validate_custom_field_definition_contract(
            field_type=self.field_type,
            activation=self.activation,
            quantity_kind=self.quantity_kind,
            canonical_unit=self.canonical_unit,
            minimum_value=self.minimum_value,
            maximum_value=self.maximum_value,
            regex=self.regex,
            decimal_scale=self.decimal_scale,
            max_values=self.max_values,
            text_max_length=self.text_max_length,
            validation_rule=self.validation_rule,
            mappings=self.mappings,
            choice_set=self.choice_set,
            object_types=object_types,
            management_kind=self.management_kind,
            lifecycle=self.lifecycle,
            required=self.required,
            nullable=self.nullable,
            name=self.name,
            namespace=self.namespace,
        )

    def get_absolute_url(self):
        return reverse("extras:customfield_detail", kwargs={"pk": self.pk})

    @property
    def is_asset_type_spec(self):
        """True when this field applies to AssetType (a hardware specification).
        Template-friendly replacement for the retired model_level flag."""
        return self.object_types.filter(app_label="assets", model="assettype").exists()


class CustomFieldset(_ManagedDefinitionMixin, ChangeLoggingMixin, BaseModel):
    changelog_global = True  # global config → changelog attributed to tenant=None
    objects = models.Manager()
    fields = models.ManyToManyField(
        CustomField,
        related_name="fieldsets",
        through="CustomFieldsetField",
        blank=True,
        verbose_name=_("Custom Fields"),
    )
    namespace = models.CharField(
        max_length=62,
        default="local",
        validators=[_DEFINITION_NAMESPACE_VALIDATOR],
    )
    connector_identity = models.CharField(max_length=71, null=True, blank=True, db_index=True)
    slug = models.CharField(
        max_length=127,
        validators=[RegexValidator(r"^[a-z0-9][a-z0-9._-]{0,126}$")],
    )
    label = models.CharField(max_length=200, blank=True, default="")
    description = models.TextField(max_length=4096, blank=True, default="")
    replaced_by = models.CharField(max_length=190, null=True, blank=True)

    immutable_fields = ("namespace", "slug", "connector_identity")

    class Meta:
        ordering = ["namespace", "slug"]
        verbose_name = _("Custom Fieldset")
        verbose_name_plural = _("Custom Fieldsets")
        constraints = [
            models.UniqueConstraint(fields=["namespace", "slug"], name="unique_customfieldset_identity"),
        ]

    def __str__(self):
        return self.label

    def get_absolute_url(self):
        return reverse("extras:customfieldset_detail", kwargs={"pk": self.pk})


class CustomFieldsetField(BaseModel):
    fieldset = models.ForeignKey(CustomFieldset, on_delete=models.CASCADE, related_name="field_memberships")
    custom_field = models.ForeignKey(CustomField, on_delete=models.PROTECT, related_name="fieldset_memberships")
    position = models.PositiveIntegerField()

    class Meta:
        ordering = ["position", "custom_field__name"]
        constraints = [
            models.UniqueConstraint(fields=["fieldset", "custom_field"], name="unique_customfieldset_field"),
            models.UniqueConstraint(
                fields=["fieldset", "position"],
                name="unique_customfieldset_position",
                deferrable=models.Deferrable.DEFERRED,
            ),
            models.CheckConstraint(
                condition=models.Q(position__gte=1, position__lte=1000000),
                name="customfieldset_position_range",
            ),
        ]

    def clean(self):
        super().clean()
        if self.custom_field_id and self.custom_field.activation == CustomField.ACTIVATION_GLOBAL:
            raise ValidationError({"custom_field": _("Global fields cannot join a fieldset.")})

    def __str__(self):
        return f"{self.fieldset}: {self.custom_field}"


_TRANSLATION_LOCALE_VALIDATOR = RegexValidator(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


class _DefinitionTranslationMixin(models.Model):
    """Per-locale label row for shipped vocabulary.

    The canonical label always stays on the base entity; a translation row only
    overrides it for one locale. Resolution falls back from the requested
    locale to the base label, so a missing row is never an error.
    """

    changelog_global = True  # global reference data → changelog attributed to tenant=None

    locale = models.CharField(
        max_length=16,
        validators=[_TRANSLATION_LOCALE_VALIDATOR],
        verbose_name=_("Locale"),
        help_text=_("Language code, for example de or pt-br."),
    )
    label = models.CharField(max_length=200, verbose_name=_("Translated Label"))

    class Meta:
        abstract = True


class CustomFieldTranslation(_DefinitionTranslationMixin, ChangeLoggingMixin, BaseModel):
    """Translated label, help text and unit token of one field definition."""

    objects = models.Manager()

    custom_field = models.ForeignKey(
        CustomField, on_delete=models.CASCADE, related_name="translations", verbose_name=_("Custom Field")
    )
    help_text = models.TextField(max_length=4096, blank=True, default="", verbose_name=_("Translated Help Text"))
    unit_label = models.CharField(
        max_length=32,
        blank=True,
        default="",
        verbose_name=_("Translated Unit"),
        help_text=_("Display token for a word-like canonical unit, for example ppm for pages_per_minute."),
    )

    class Meta:
        ordering = ["custom_field__name", "locale"]
        verbose_name = _("Custom Field Translation")
        verbose_name_plural = _("Custom Field Translations")
        constraints = [
            models.UniqueConstraint(fields=["custom_field", "locale"], name="unique_customfieldtranslation_locale"),
        ]

    def __str__(self):
        return f"{self.custom_field.name} [{self.locale}]: {self.label}"


class CustomFieldChoiceTranslation(_DefinitionTranslationMixin, ChangeLoggingMixin, BaseModel):
    """Translated label of one choice of a choice set."""

    objects = models.Manager()

    choice = models.ForeignKey(
        CustomFieldChoice, on_delete=models.CASCADE, related_name="translations", verbose_name=_("Choice")
    )

    class Meta:
        ordering = ["choice__choice_set_id", "choice__position", "locale"]
        verbose_name = _("Custom Field Choice Translation")
        verbose_name_plural = _("Custom Field Choice Translations")
        constraints = [
            models.UniqueConstraint(fields=["choice", "locale"], name="unique_customfieldchoicetranslation_locale"),
        ]

    def __str__(self):
        return f"{self.choice.key} [{self.locale}]: {self.label}"


class CustomFieldsetTranslation(_DefinitionTranslationMixin, ChangeLoggingMixin, BaseModel):
    """Translated section (fieldset) label and description."""

    objects = models.Manager()

    fieldset = models.ForeignKey(
        CustomFieldset, on_delete=models.CASCADE, related_name="translations", verbose_name=_("Custom Fieldset")
    )
    description = models.TextField(max_length=4096, blank=True, default="", verbose_name=_("Translated Description"))

    class Meta:
        ordering = ["fieldset__namespace", "fieldset__slug", "locale"]
        verbose_name = _("Custom Fieldset Translation")
        verbose_name_plural = _("Custom Fieldset Translations")
        constraints = [
            models.UniqueConstraint(fields=["fieldset", "locale"], name="unique_customfieldsettranslation_locale"),
        ]

    def __str__(self):
        return f"{self.fieldset.slug} [{self.locale}]: {self.label}"

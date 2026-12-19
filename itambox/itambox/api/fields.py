from collections.abc import Iterable
from typing import Any, cast

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist, ObjectDoesNotExist
from django.db import models
from django.db.models import Model, QuerySet
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.relations import PKOnlyObject, PrimaryKeyRelatedField, RelatedField

from core.managers import (
    Scope,
    TenantScopeDeclaration,
    allowed_tenant_ids_for_scope,
    tenant_scope_declaration,
)


def _int_or_unchanged(value: str) -> int | str:
    """Return ``value`` as an int when it parses as one, else unchanged."""
    try:
        return int(value)
    except ValueError:
        return value


class ChoiceField(serializers.Field[object, object, dict[str, object] | None, object]):
    """
    Represent a ChoiceField as {'value': <DB value>, 'label': <string>}. Accepts a single value on write.
    """

    # typing: third-party-untyped: DRF field constructors accept extensible keyword options
    def __init__(
        self,
        choices: Iterable[tuple[object, object]],
        allow_blank: bool = False,
        **kwargs: Any,
    ) -> None:
        self.choiceset = tuple(choices)
        self.allow_blank = allow_blank
        self._choices = dict(list(self.choiceset))

        super().__init__(**kwargs)

    # typing: third-party-untyped: DRF passes empty sentinels and parser-native values
    def validate_empty_values(self, data: Any) -> tuple[bool, Any]:
        if data is None:
            if self.allow_null:
                return True, None
            data = ""
        return super().validate_empty_values(data)

    def to_representation(self, obj: object) -> dict[str, object] | None:
        if obj != "":
            return {
                "value": obj,
                "label": self._choices.get(obj, ""),
            }
        return None

    # typing: third-party-untyped: DRF passes parser-native choice values
    def to_internal_value(self, data: Any) -> object:
        if data == "":
            if self.allow_blank:
                return data
            raise ValidationError(_("This field may not be blank."))

        if isinstance(data, (dict, list)):
            raise ValidationError(
                _('Value must be passed directly (e.g. "foo": 123); do not use a dictionary or list.')
            )

        if hasattr(data, "lower"):
            if data.lower() == "true":
                data = True
            elif data.lower() == "false":
                data = False
            else:
                data = _int_or_unchanged(data)

        if self._is_choice(data):
            return data

        raise ValidationError(_("{value} is not a valid choice.").format(value=data))

    def _is_choice(self, data: object) -> bool:
        try:
            return data in self._choices
        except TypeError:
            # An unhashable value cannot be one of the choices.
            return False

    @property
    def choices(self) -> dict[object, object]:
        return self._choices


def _scoped_gfk_target_queryset(model_class: type[Model], scope: Scope) -> QuerySet:
    """Rows of ``model_class`` permitted in ``scope``, failing closed.

    Uses the model's explicit ``for_scope`` when its manager provides one.
    Models whose default manager is a plain manager are resolved through their
    scope declaration over the allowed tenant ids; unknown declarations fail
    closed instead of reading unscoped.
    """
    queryset = model_class._default_manager.all()
    if scope.kind == Scope.DENIED:
        return queryset.none()
    if scope.kind == Scope.SYSTEM:
        return queryset
    if hasattr(queryset, "for_scope"):
        return queryset.for_scope(scope)
    declaration = tenant_scope_declaration(model_class)
    if declaration.strategy == TenantScopeDeclaration.NONE:
        if not hasattr(model_class, "tenant"):
            return queryset
        return queryset.none()
    allowed_tenant_ids = allowed_tenant_ids_for_scope(scope)
    if declaration.strategy == TenantScopeDeclaration.FIELD:
        condition = models.Q(tenant_id__in=allowed_tenant_ids)
        if declaration.allow_global:
            condition |= models.Q(tenant__isnull=True)
        return queryset.filter(condition)
    if declaration.strategy == TenantScopeDeclaration.LOOKUP and declaration.lookup:
        condition = models.Q(**{f"{declaration.lookup}_id__in": allowed_tenant_ids})
        if not declaration.deny_global:
            condition |= models.Q(**{f"{declaration.lookup}__isnull": True})
        return queryset.filter(condition)
    return queryset.none()


def validate_gfk_target_tenant(content_type: ContentType | None, object_id: object | None) -> object | None:
    """Validate that a generic-FK write ``(content_type, object_id)`` targets an
    object visible within the current ``Scope``, and return the resolved object.

    Generic-FK serializers accept an arbitrary ``content_type`` + ``object_id``
    pair. Without this check a user in tenant A can attach (contact / license /
    subscription / journal) records to objects owned by tenant B simply by
    supplying that object's id (cross-tenant write / existence oracle).

    Targets are always resolved through the same explicit scope as reads
    (``for_scope(Scope.current())``); a model whose manager cannot scope fails
    closed unless its scope declaration is tenantless/global. Objects with no
    tenant (global/shared catalogue rows) remain visible where the declaration
    permits them.
    """

    if content_type is None or object_id is None:
        return None
    model_class = content_type.model_class()
    if model_class is None:
        raise ValidationError(_("Invalid content type."))
    pk_field = model_class._meta.pk
    if not isinstance(getattr(pk_field, "target_field", pk_field), models.IntegerField):
        raise ValidationError(_("Referenced object was not found in the current tenant or belongs to another tenant."))
    try:
        target_id = int(object_id)
    except (TypeError, ValueError):
        raise ValidationError(
            _("Referenced object was not found in the current tenant or belongs to another tenant.")
        ) from None
    target = _scoped_gfk_target_queryset(model_class, Scope.current()).filter(pk=target_id).first()
    if target is None:
        raise ValidationError(_("Referenced object was not found in the current tenant or belongs to another tenant."))
    return target


def validate_gfk_content_type_limit(
    content_type: ContentType | None, model: type[Model], field_name: str = "content_type"
) -> None:
    """Enforce the model FK field's ``limit_choices_to`` for a GFK content type.

    DRF applies ``limit_choices_to`` to fields it generates, but a custom
    ``ContentTypeField(queryset=ContentType.objects.all())`` or a manually
    assembled field bypasses that filtered queryset. Check the model field's
    declaration explicitly so an excluded content type is rejected.
    """
    if content_type is None:
        return
    try:
        model_field = model._meta.get_field(field_name)
    except FieldDoesNotExist:
        return
    limit_choices_to = model_field.get_limit_choices_to()
    if not limit_choices_to:
        return
    if isinstance(limit_choices_to, dict) and set(limit_choices_to) == {"model__in"}:
        allowed_models = set(limit_choices_to["model__in"])
        if content_type.model in allowed_models:
            return
        raise ValidationError(_("This content type is not allowed."))
    queryset = ContentType.objects.filter(pk=content_type.pk)
    if isinstance(limit_choices_to, models.Q):
        queryset = queryset.filter(limit_choices_to)
    else:
        queryset = queryset.filter(**limit_choices_to)
    if not queryset.exists():
        raise ValidationError(_("This content type is not allowed."))


@extend_schema_field(OpenApiTypes.STR)
class ContentTypeField(RelatedField[ContentType, object, str]):
    """
    Represent a ContentType as '<app_label>.<model>'
    """

    default_error_messages = {
        "does_not_exist": _("Invalid content type: {content_type}"),
        "invalid": _("Invalid value. Specify a content type as '<app_label>.<model_name>'."),
    }

    # typing: third-party-untyped: DRF passes parser-native content-type values
    def to_internal_value(self, data: Any) -> ContentType:
        try:
            app_label, model = data.split(".")
            return ContentType.objects.get_by_natural_key(app_label=app_label, model=model)
        except ObjectDoesNotExist:
            self.fail("does_not_exist", content_type=data)
        except (AttributeError, TypeError, ValueError):
            self.fail("invalid")

    def to_representation(self, obj: ContentType | PKOnlyObject) -> str:
        obj = cast(ContentType, obj)
        return f"{obj.app_label}.{obj.model}"


class SerializedPKRelatedField(PrimaryKeyRelatedField[Model]):
    """
    Extends PrimaryKeyRelatedField to return a serialized object on read.
    """

    # typing: third-party-untyped: DRF field constructors accept extensible keyword options
    # typing: third-party-untyped: nested serializer classes have heterogeneous model parameters
    def __init__(self, serializer: type[serializers.Serializer[Any]], nested: bool = False, **kwargs: Any) -> None:
        self.serializer = serializer
        self.nested = nested
        self.pk_field = kwargs.pop("pk_field", None)
        super().__init__(**kwargs)

    # typing: third-party-untyped: DRF relation hooks may receive a PK-only proxy or arbitrary model value
    def to_representation(self, value: Model | PKOnlyObject) -> object:
        return self.serializer(value, nested=self.nested, context={"request": self.context["request"]}).data

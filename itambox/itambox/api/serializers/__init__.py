import builtins
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Model
from rest_framework import serializers

from core.choices import ObjectChangeActionChoices
from core.managers import Scope
from core.models import ObjectChange
from itambox.api.base import BaseModelSerializer
from itambox.api.fields import ChoiceField, ContentTypeField
from itambox.api.gfk_fields import GFKSerializerField
from itambox.api.serializers.bulk import BulkOperationSerializer
from itambox.api.serializers.features import ChangeLogMessageSerializer

User = get_user_model()


__all__ = (
    "BulkOperationSerializer",
    "ChangeLogMessageSerializer",
    "ContentTypeSerializer",
    "GenericObjectSerializer",
    "GFKSerializerField",
    "NestedUserSerializer",
    "ObjectChangeSerializer",
)


class GenericObjectSerializer(serializers.Serializer[Model]):
    object_type = ContentTypeField(queryset=ContentType.objects.all())
    object_id = serializers.IntegerField()
    object = GFKSerializerField(read_only=True)

    # typing: third-party-untyped: DRF passes parser-native generic-object input
    def to_internal_value(self, data: Any) -> Model:
        data = super().to_internal_value(data)
        model: type[Model] | None = data["object_type"].model_class()
        if model is None:
            raise serializers.ValidationError({"object_type": "Invalid object type."})
        # typing: django-plugin-limit: type[Model] does not expose the runtime objects manager
        queryset = model.objects.all()  # type: ignore[attr-defined]
        if hasattr(queryset, "for_scope"):
            queryset = queryset.for_scope(Scope.current())
        try:
            obj: Model = queryset.get(pk=data["object_id"])
        except ObjectDoesNotExist:
            raise serializers.ValidationError({"object_id": "Specified object does not exist."}) from None
        return obj

    def to_representation(self, instance: Model) -> dict[str, builtins.object]:
        ct = ContentType.objects.get_for_model(instance)
        return {
            "object_type": f"{ct.app_label}.{ct.model}",
            "object_id": instance.pk,
            # Reuse the BOUND field (self.fields['object']) rather than a fresh
            # GFKSerializerField(): the bound field inherits this serializer's
            # context, so GFKSerializerField.to_representation can read
            # context['request']. A fresh instance has empty context -> KeyError.
            "object": self.fields["object"].to_representation(instance) if "request" in self.context else None,
        }


class ContentTypeSerializer(serializers.ModelSerializer[ContentType]):
    url = serializers.HyperlinkedIdentityField(view_name="api:core_api:contenttype-detail")

    class Meta:
        model = ContentType
        fields = ["id", "url", "app_label", "model"]


class NestedUserSerializer(BaseModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username"]
        brief_fields = ["id", "username"]


class ObjectChangeSerializer(BaseModelSerializer):
    url = serializers.HyperlinkedIdentityField(view_name="api:core_api:objectchange-detail")
    user = NestedUserSerializer(read_only=True)
    action = ChoiceField(choices=ObjectChangeActionChoices(), read_only=True)
    changed_object_type = ContentTypeField(read_only=True)
    changed_object = serializers.SerializerMethodField(read_only=True)
    display = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ObjectChange
        fields = [
            "id",
            "url",
            "display",
            "time",
            "user",
            "user_name",
            "request_id",
            "action",
            "changed_object_type",
            "changed_object_id",
            "changed_object",
            "prechange_data",
            "postchange_data",
            "object_repr",
            "object_type_repr",
        ]
        brief_fields = ["id", "url", "display", "time", "user", "action", "object_repr"]

    def get_display(self, obj: ObjectChange) -> str:
        action_label = obj.get_action_display()
        user_display = obj.user.username if obj.user else obj.user_name
        return f"{obj.object_type_repr or obj.changed_object_type}: {obj.object_repr} {action_label} by {user_display}"

    def get_changed_object(self, obj: ObjectChange) -> dict[str, object] | None:
        if obj.changed_object is None:
            return None
        return {
            "id": obj.changed_object_id,
            "object_type": str(obj.changed_object_type),
            "display": obj.object_repr,
        }

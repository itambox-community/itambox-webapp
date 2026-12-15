from django.db.models import Count
from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

from extras.filters import (
    CustomFieldFilterSet,
    CustomFieldsetFilterSet,
)
from extras.forms import (
    CustomFieldFilterForm,
    CustomFieldForm,
    CustomFieldsetFilterForm,
    CustomFieldsetForm,
)
from extras.models import (
    CustomField,
    CustomFieldset,
)
from extras.tables import (
    CustomFieldsetTable,
    CustomFieldTable,
)
from itambox.panels import Panel
from itambox.views.generic import (
    ObjectBulkDeleteView,
    ObjectBulkEditView,
    ObjectDeleteView,
    ObjectDetailView,
    ObjectEditView,
    ObjectListView,
)
from itambox.views.generic.mixins import is_managed_definition


class ManagedDefinitionDetailView(ObjectDetailView):
    def _build_mutation_context(self, obj, app_label, model_name):
        context = super()._build_mutation_context(obj, app_label, model_name)
        if is_managed_definition(obj):
            context.update(can_change=False, can_delete=False, edit_url=None, delete_url=None)
        return context


class CustomFieldListView(ObjectListView):
    queryset = CustomField.objects.all()
    filterset = CustomFieldFilterSet
    filterset_form = CustomFieldFilterForm
    table = CustomFieldTable
    action_buttons = ("add",)


class CustomFieldDetailView(ManagedDefinitionDetailView):
    queryset = CustomField.objects.all()

    layout = (((Panel("info", _("Custom Field Details")),),),)


class CustomFieldEditView(ObjectEditView):
    queryset = CustomField.objects.all()
    model = CustomField
    model_form = CustomFieldForm
    template_name = "generic/object_edit.html"
    default_return_url = "extras:customfield_list"


class CustomFieldDeleteView(ObjectDeleteView):
    queryset = CustomField.objects.all()
    model = CustomField
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("extras:customfield_list")


class CustomFieldBulkEditView(ObjectBulkEditView):
    queryset = CustomField.objects.all()


class CustomFieldBulkDeleteView(ObjectBulkDeleteView):
    queryset = CustomField.objects.all()


# Custom Fieldsets
class CustomFieldsetListView(ObjectListView):
    queryset = CustomFieldset.objects.annotate(fields_count=Count("fields"))
    filterset = CustomFieldsetFilterSet
    filterset_form = CustomFieldsetFilterForm
    table = CustomFieldsetTable
    action_buttons = ("add",)


class CustomFieldsetDetailView(ManagedDefinitionDetailView):
    queryset = CustomFieldset.objects.all().prefetch_related("fields", "asset_type_memberships")

    layout = (((Panel("info", _("Custom Field Set Details")),),),)

    def get_object_display(self, obj):
        return obj.label or obj.slug


class CustomFieldsetEditView(ObjectEditView):
    queryset = CustomFieldset.objects.all()
    model = CustomFieldset
    model_form = CustomFieldsetForm
    template_name = "generic/object_edit.html"
    default_return_url = "extras:customfieldset_list"


class CustomFieldsetDeleteView(ObjectDeleteView):
    queryset = CustomFieldset.objects.all()
    model = CustomFieldset
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("extras:customfieldset_list")


class CustomFieldsetBulkEditView(ObjectBulkEditView):
    queryset = CustomFieldset.objects.all()


class CustomFieldsetBulkDeleteView(ObjectBulkDeleteView):
    queryset = CustomFieldset.objects.all()

from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

from assets.models import Asset
from assets.tables import AssetTable  # Import AssetTable
from core.managers import Scope
from extras.filters import (
    TagFilter,
)
from extras.forms import (
    TagFilterForm,
    TagForm,
)
from extras.models import (
    Tag,
)
from extras.tables import (
    TagTable,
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


class TagDetailView(ObjectDetailView):
    queryset = Tag.objects.all()
    template_name = "extras/tags/tag_detail.html"

    layout = (((Panel("info", _("Tag Details")),),),)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tag = self.object

        # Tag is global; the reverse manager is unscoped, so resolve through the scoped manager.
        related_assets = Asset.objects.for_scope(Scope.current()).filter(tags=tag)

        # Create and configure the assets table
        assets_table = AssetTable(related_assets, request=self.request)
        # Disable pagination for related table
        assets_table.configure(self.request, paginate=False)

        context["assets_table"] = assets_table
        return context


class TagCreateView(ObjectEditView):
    model_form = TagForm
    template_name = "generic/object_edit.html"
    default_return_url = "extras:tag_list"


class TagUpdateView(ObjectEditView):
    queryset = Tag.objects.all()
    model_form = TagForm
    template_name = "generic/object_edit.html"
    default_return_url = "extras:tag_list"


class TagDeleteView(ObjectDeleteView):
    queryset = Tag.objects.all()
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("extras:tag_list")


# Refactor tag_list to CBV
class TagListView(ObjectListView):
    queryset = Tag.objects.all()
    filterset = TagFilter
    filterset_form = TagFilterForm  # Assuming TagFilterForm exists
    table = TagTable
    action_buttons = ("add",)  # Add create button
    template_name = "generic/object_list.html"  # Use base template


class TagBulkEditView(ObjectBulkEditView):
    queryset = Tag.objects.all()


class TagBulkDeleteView(ObjectBulkDeleteView):
    queryset = Tag.objects.all()

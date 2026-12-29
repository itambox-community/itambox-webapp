from django.db.models import Count, Prefetch, Q
from django.urls import reverse, reverse_lazy
from django.utils.translation import gettext_lazy as _
from django_tables2 import RequestConfig

from assets.models.catalog import scoped_related_count
from core.managers import Scope
from inventory.models import Accessory, Component, Consumable
from inventory.tables import AccessoryTable, ComponentTable, ConsumableTable
from itambox.panels import Panel
from itambox.utils import get_paginate_count
from itambox.views.generic import (
    ObjectCloneView,
    ObjectDeleteView,
    ObjectDetailView,
    ObjectEditView,
    ObjectListView,
)
from software.models import Software
from software.tables import SoftwareTable

from .. import filters, forms, tables
from ..models import Asset, AssetType, Manufacturer


class ManufacturerListView(ObjectListView):
    queryset = Manufacturer.objects.prefetch_related("tags")
    filterset = filters.ManufacturerFilterSet
    filterset_form = forms.ManufacturerFilterForm
    table = tables.ManufacturerTable
    action_buttons = ("add",)

    def get_queryset(self):
        queryset = super().get_queryset()
        assets = Asset.objects.for_scope(Scope.current())
        return queryset.annotate(
            asset_count=scoped_related_count(assets, "asset_type__manufacturer_id"),
            asset_type_count=Count(
                "asset_types",
                filter=Q(asset_types__deleted_at__isnull=True),
                distinct=True,
            ),
        )


class ManufacturerDetailView(ObjectDetailView):
    # The asset-type tab renders manufacturer, category and tags per row; load them
    # with the prefetched types instead of per row. The previous additional
    # ``asset_types__assets`` prefetch loaded every asset of every type without a
    # consumer in this view (#1322).
    queryset = Manufacturer.objects.prefetch_related(
        Prefetch(
            "asset_types",
            queryset=AssetType.objects.select_related("manufacturer", "category").prefetch_related("tags"),
        )
    )

    layout = (((Panel("info", _("Manufacturer Details")),),),)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        manufacturer = self.get_object()

        asset_types_table = tables.AssetTypeTable(manufacturer.asset_types.all(), request=self.request)
        RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(
            asset_types_table
        )

        manufacturer_assets = tables.with_asset_table_relations(
            Asset.objects.for_scope(Scope.current()).filter(asset_type__manufacturer=manufacturer)
        )
        assets_table = tables.AssetTable(manufacturer_assets, request=self.request)
        RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(assets_table)

        related_objects_list = []
        asset_count = manufacturer_assets.count()
        if asset_count:
            related_objects_list.append(
                {
                    "label": "Assets",
                    "count": asset_count,
                    "url": f"{reverse('assets:asset_list')}?manufacturer={manufacturer.slug}",
                }
            )
        assettype_count = manufacturer.asset_types.count()
        if assettype_count:
            related_objects_list.append(
                {
                    "label": "Asset Types",
                    "count": assettype_count,
                    "url": f"{reverse('assets:assettype_list')}?manufacturer={manufacturer.slug}",
                }
            )

        context["asset_types_table"] = asset_types_table
        context["assets_table"] = assets_table
        context["related_objects_list"] = related_objects_list
        context["contact_assignments"] = list(
            manufacturer.contacts.visible_in(Scope.current()).select_related("contact", "role")
        )

        # Components

        comp_qs = (
            Component.objects.for_scope(Scope.current())
            .filter(manufacturer=manufacturer)
            .select_related("tenant", "manufacturer", "category")
            .prefetch_related("tags")
            .with_counts()
        )
        components_table = ComponentTable(comp_qs, request=self.request)
        RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(components_table)
        context["components_table"] = components_table

        # Accessories

        acc_qs = (
            Accessory.objects.for_scope(Scope.current())
            .filter(manufacturer=manufacturer)
            .select_related("tenant", "manufacturer", "category")
            .prefetch_related("tags")
            .with_counts()
        )
        accessories_table = AccessoryTable(acc_qs, request=self.request)
        RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(
            accessories_table
        )
        context["accessories_table"] = accessories_table

        # Consumables

        con_qs = (
            Consumable.objects.for_scope(Scope.current())
            .filter(manufacturer=manufacturer)
            .select_related("tenant", "manufacturer", "category")
            .prefetch_related("tags")
            .with_counts()
        )
        consumables_table = ConsumableTable(con_qs, request=self.request)
        RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(
            consumables_table
        )
        context["consumables_table"] = consumables_table

        # Software products

        sw_qs = (
            Software.objects.for_scope(Scope.current())
            .filter(manufacturer=manufacturer)
            .select_related("manufacturer")
            .prefetch_related("tags")
            .annotate(
                _installed_count=Count("installed_instances", distinct=True),
                _license_count=Count("licenses", filter=Q(licenses__deleted_at__isnull=True), distinct=True),
            )
        )
        software_table = SoftwareTable(sw_qs, request=self.request)
        RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(software_table)
        context["software_table"] = software_table

        return context


class ManufacturerEditView(ObjectEditView):
    queryset = Manufacturer.objects.all()
    model = Manufacturer
    model_form = forms.ManufacturerForm
    template_name = "generic/object_edit.html"


class ManufacturerCloneView(ObjectCloneView):
    model = Manufacturer
    model_form = forms.ManufacturerForm
    template_name = "generic/object_edit.html"
    default_return_url = "assets:manufacturer_list"


class ManufacturerDeleteView(ObjectDeleteView):
    queryset = Manufacturer.objects.all()
    model = Manufacturer
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("assets:manufacturer_list")
